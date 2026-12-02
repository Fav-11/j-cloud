"""Pure B2 worker signing and retry contracts. No routes, sends or DB changes.
Verification alone is NOT replay protection: consume the nonce durably before
claiming a job. Never run a payment/file operation in a delivery retry worker.
"""
from dataclasses import dataclass
import hashlib
import hmac
import re

OPAQUE=re.compile(r'[A-Za-z0-9_-]{43}\Z')
HEX=re.compile(r'[0-9a-f]{64}\Z')
DECIMAL=re.compile(r'[0-9]{1,12}\Z')
ORIGIN='https://j-cloud-online.fastapicloud.dev'
PATH='/api/v1/notifications/b2/dispatch'
DOMAIN='jcloud-notification-worker-v1'
MAX_AGE=180
MAX_FUTURE=30
MAX_ATTEMPTS=8
ALLOWED_STATUSES=frozenset(('fcm_accepted','fcm_rejected','send_outcome_unknown','sender_unavailable'))
# B2b automatic account events. b1_test is NOT an event kind.
EVENT_KINDS=frozenset(('payment_success','cloud_save_done','cloud_save_failed','laptop_offline','laptop_online','payment_review','server_restarted','account_deletion','premium_ended'))  # B2c cloud saves, B2d laptop presence, B2e payment review, B2f server restart, account deletion, Stage 3 Premium downgrade

@dataclass(frozen=True)
class VerifiedWake:
    nonce: str
    timestamp: int
    retain_nonce_until: int

@dataclass(frozen=True)
class DeliveryDecision:
    state: str
    retry_after_seconds: int | None=None

def _opaque(value):
    return isinstance(value,str) and OPAQUE.fullmatch(value) is not None

def canonical_wake(timestamp,nonce,*,origin=ORIGIN,path=PATH,body=b'{}'):
    if not isinstance(timestamp,str) or DECIMAL.fullmatch(timestamp) is None:
        raise ValueError('Invalid wake timestamp')
    if not _opaque(nonce) or origin!=ORIGIN or path!=PATH or body!=b'{}':
        raise ValueError('Invalid wake request')
    return (DOMAIN+'\nPOST\n'+origin+'\n'+path+'\n'+timestamp+'\n'+nonce+'\n'+hashlib.sha256(body).hexdigest()).encode('ascii')

def sign_wake(key,timestamp,nonce,**kwargs):
    if not _opaque(key):
        raise ValueError('Invalid worker key')
    return hmac.new(key.encode('ascii'),canonical_wake(timestamp,nonce,**kwargs),hashlib.sha256).hexdigest()

def verify_wake(key,timestamp,nonce,signature,*,now,origin=ORIGIN,path=PATH,body=b'{}'):
    try:
        if type(now) is not int or not isinstance(signature,str) or HEX.fullmatch(signature) is None:
            return None
        value=int(timestamp) if isinstance(timestamp,str) and DECIMAL.fullmatch(timestamp) else None
        if value is None or value<now-MAX_AGE or value>now+MAX_FUTURE:
            return None
        expected=sign_wake(key,timestamp,nonce,origin=origin,path=path,body=body)
        if not hmac.compare_digest(expected,signature):
            return None
        # Retain an extra minute beyond the complete validity window. DB nonce
        # inserts additionally re-check the clock and have a 5s statement limit.
        return VerifiedWake(nonce,value,value+MAX_AGE+61)
    except (ValueError,TypeError,UnicodeError,OverflowError):
        return None

def delivery_decision(outcome,attempt,*,now,expires_at,claimed=False,eligible=True):
    if type(attempt) is not int or not 1<=attempt<=MAX_ATTEMPTS:
        raise ValueError('Invalid attempt count')
    if type(now) is not int or type(expires_at) is not int or type(claimed) is not bool or type(eligible) is not bool:
        raise ValueError('Invalid delivery state')
    if claimed:
        return DeliveryDecision('received')
    if not eligible:
        return DeliveryDecision('suppressed')
    if now>=expires_at:
        return DeliveryDecision('expired')
    if not isinstance(outcome,str) or outcome not in ALLOWED_STATUSES:
        raise ValueError('Unknown sender outcome')
    if outcome=='fcm_accepted':
        return DeliveryDecision('accepted')  # Not proof of receipt/display.
    if outcome=='fcm_rejected':
        return DeliveryDecision('rejected')  # B1 lacks safe permanent/transient classification.
    if attempt==MAX_ATTEMPTS:
        return DeliveryDecision('exhausted')
    delay=min(30*(2**(attempt-1)),900)
    return DeliveryDecision('expired') if now+delay>=expires_at else DeliveryDecision('retry',delay)
