"""GitHub'da PR, GitLab'da MR açar.

Plan: Hafta 4, Pazartesi (GitHub) ve Salı (GitLab).
"""

from ..models import RiskReport


def open_pull_request(repo: str, branch: str, report: RiskReport, draft: bool) -> str:
    """PR/MR açar ve adresini döner. Yüksek riskte draft=True kullanılır."""
    raise NotImplementedError("Hafta 4: PR/MR açma")
