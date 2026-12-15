"""The ``ComplianceCheck`` detection validator and the rule types its policy is built from.

The public surface is the validator class plus the types a caller needs to construct it:
:class:`LiteralRule`, :class:`PatternRule`, :class:`TopicRule`, and :class:`Severity`. They are
exported here because they are constructor arguments, so a caller must be able to import them.
Everything else in this package (matching-copy preparation, the judge protocol) is an
implementation detail.

Example:
    >>> from aegis.validators.detection import ComplianceCheck
    >>> from aegis.validators.detection.compliance_check import LiteralRule
    >>> check = ComplianceCheck(rules=[LiteralRule(id="no-bribery", terms=["bribe"])])
"""

from aegis.validators.detection.compliance_check._rules import LiteralRule, PatternRule, Severity, TopicRule
from aegis.validators.detection.compliance_check._validator import ComplianceCheck

__all__ = ["ComplianceCheck", "LiteralRule", "PatternRule", "Severity", "TopicRule"]
