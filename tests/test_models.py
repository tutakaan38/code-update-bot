from code_update_bot.models import (
    Change,
    ChangeKind,
    OutdatedDependency,
    RiskLevel,
    RiskReport,
)


def test_change_olusturma():
    c = Change(
        package="pydantic",
        old_version="1.10.13",
        new_version="2.5.0",
        kind=ChangeKind.RENAMED,
        symbol="pydantic.BaseModel.dict",
        new_symbol="pydantic.BaseModel.model_dump",
        description="dict() yerine model_dump() kullanılmalı",
        source="api_diff",
    )
    assert c.kind == ChangeKind.RENAMED
    assert c.confidence == 1.0


def test_major_surum_tespiti():
    assert OutdatedDependency("pydantic", "1.10.13", "2.5.0", "python").is_major
    assert not OutdatedDependency("requests", "2.31.0", "2.32.3", "python").is_major


def test_risk_raporu_varsayilanlari():
    r = RiskReport("pydantic", "1.10.13", "2.5.0")
    assert r.level == RiskLevel.LOW
    assert r.changes == [] and r.usages == []
