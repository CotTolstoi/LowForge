"""Conservative masking for credentials in persisted logs and check reports."""
import re

_PATTERNS=(
    re.compile(r'\bAKIA[0-9A-Z]{16}\b'),
    re.compile(r'(?i)(\bBearer\s+)[A-Za-z0-9._~+/=-]{12,}'),
    re.compile(r'''(?i)((?:\b|_)(?:api[_-]?key|client[_-]?secret|access[_-]?token|refresh[_-]?token|password|passwd)\b["']?\s*[:=]\s*["']?)(?![A-Za-z_][\w.]*\()[^\s"'&,;]{8,}'''),
    re.compile(r'\b(?:sk-(?:[A-Za-z]+-)*[A-Za-z0-9_-]{24,}|AIza[0-9A-Za-z_-]{35})'),
    re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----[\s\S]*?-----END (?:RSA |EC |OPENSSH )?PRIVATE KEY-----'),
)


def _mask_value(match):
    """Keep plain code such as `self._password = raw_password`: a variable name is not a credential."""
    text=match.group(0)
    if re.fullmatch(r'_[A-Za-z_]+ = [A-Za-z.]*[_.][A-Za-z_.]*',text):
        return text
    return match.group(1)+'[REDACTED]'


def redact(value):
    """Mask common credential forms while preserving useful context around them."""
    text=str(value)
    text=_PATTERNS[0].sub('[REDACTED_AWS_KEY]',text)
    text=_PATTERNS[1].sub(r'\1[REDACTED]',text)
    text=_PATTERNS[2].sub(_mask_value,text)
    text=_PATTERNS[3].sub('[REDACTED_API_KEY]',text)
    return _PATTERNS[4].sub('[REDACTED_PRIVATE_KEY]',text)
