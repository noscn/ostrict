"""Static Ground Rules Linter: orchestrates SV-R1 through SV-R10 over a view.

ERROR findings block compilation (``ensure_valid``); WARN/POLICY findings are
for CI mode (``ostrict lint``).
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields

from ..compiler.resolver import build_graph
from ..models.ast import SemanticView
from ..models.errors import CompilerError, LintFinding, Severity
from . import rules_governance, rules_logic, rules_structure

DEFAULT_SECURITY_DENY = (
    "email",
    "emails",
    "*_email",
    "*_emails",
    "hrbps",
    "erbps",
    "has_rights_*",
    "manager_chain_*",
    "acl_*",
    "row_access_*",
)

# Credentials and government identifiers: denied on top of whatever security_deny says, so a
# custom deny-list can never forget them. Only security_allowlist lets one through.
ALWAYS_DENY = (
    "password", "*_password", "passwd", "*_passwd", "password_hash",
    "*token", "*_secret", "secret", "api_key", "*_api_key", "apikey", "*_apikey",
    "private_key", "*_private_key",
    "ssn", "*_ssn", "passport", "passport_no", "passport_number", "*_passport",
    "identityid", "identity_id", "*_identity_id", "identity_no", "identity_number",
    "national_id", "national_id_*", "citizen_id", "citizen_id_*", "id_card", "id_card_*", "idcard*",
    "cccd", "cmnd",
)


@dataclass(frozen=True)
class LintConfig:
    security_deny: tuple[str, ...] = DEFAULT_SECURITY_DENY
    security_allowlist: tuple[str, ...] = ()
    no_pk_tables: tuple[str, ...] = ()  # SV-R2.1 event-only leaf exemption
    no_primary_date_tables: tuple[str, ...] = ()  # SV-R2.3 exemption: pure dimension tables
    max_fields_per_table: int = 50  # SV-R2.4
    max_tables: int = 10  # SV-R2.5
    max_case_conditions: int = 2  # SV-R5.1
    max_repeated_predicates: int = 5  # SV-R5.2
    max_comment_length: int = 400  # SV-R8.4

    @property
    def deny_patterns(self) -> tuple[str, ...]:
        """security_deny plus the credential / government-ID floor (ALWAYS_DENY)."""
        return (*self.security_deny, *ALWAYS_DENY)

    @classmethod
    def from_mapping(cls, cfg: dict | None) -> LintConfig:
        """Build from the ``lint:`` block of an ostrict.yml. The one reader shared by the
        CLI, the studio and the MCP server, so CI and runtime always lint the same way."""
        cfg = cfg or {}
        unknown = sorted(set(cfg) - {f.name for f in fields(cls)})
        if unknown:
            raise ValueError(f"unknown lint setting(s): {', '.join(unknown)}")
        kwargs: dict = {}
        for f in fields(cls):
            value = cfg.get(f.name)
            if value is None or (f.type.startswith("tuple") and not value):
                continue  # absent or empty: keep the default (an empty deny-list never disables it)
            kwargs[f.name] = tuple(value) if f.type.startswith("tuple") else int(value)
        return cls(**kwargs)


@dataclass
class LintReport:
    view: str
    findings: list[LintFinding] = field(default_factory=list)

    @property
    def errors(self) -> list[LintFinding]:
        return [f for f in self.findings if f.severity == Severity.ERROR]

    @property
    def warnings(self) -> list[LintFinding]:
        return [f for f in self.findings if f.severity != Severity.ERROR]

    @property
    def ok(self) -> bool:
        return not self.errors

    def codes(self) -> set[str]:
        return {f.code for f in self.findings}

    def render(self) -> str:
        head = f"view '{self.view}': {len(self.errors)} error(s), {len(self.warnings)} warning(s)"
        return "\n".join([head, *(f.render() for f in self.findings)])


ALL_RULES = [*rules_structure.RULES, *rules_logic.RULES, *rules_governance.RULES]


def lint(view: SemanticView, config: LintConfig | None = None) -> LintReport:
    cfg = config or LintConfig()
    graph = build_graph(view)
    findings: list[LintFinding] = []
    for rule in ALL_RULES:
        findings += rule(view, graph, cfg)
    return LintReport(view=view.name, findings=list(dict.fromkeys(findings)))


def ensure_valid(view: SemanticView, config: LintConfig | None = None) -> LintReport:
    """Lint and raise (with the first error's code) if any ERROR finding exists."""
    report = lint(view, config)
    if not report.ok:
        first = report.errors[0]
        rest = f" (+{len(report.errors) - 1} more)" if len(report.errors) > 1 else ""
        raise CompilerError(first.code, f"view '{view.name}' failed lint: {first.message}{rest}")
    return report
