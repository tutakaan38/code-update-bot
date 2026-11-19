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


def test_0x_surumlerde_minor_artis_major_sayilir():
    assert OutdatedDependency("x", "0.14.1", "0.15.0", "python").is_major
    assert not OutdatedDependency("x", "1.9.0", "1.10.0", "python").is_major
    assert not OutdatedDependency("x", "0.15.0", "0.15.1", "python").is_major
    assert OutdatedDependency("x", "2.9.0.post0", "4.0.0", "python").is_major


def test_change_json_gidis_donus():
    c = Change("pydantic", "1.10.13", "2.5.3", ChangeKind.BEHAVIOR, "pydantic.fields.Field",
               None, "varsayılan değişti", "api_diff", 1.0)
    data = c.to_dict()
    assert data["kind"] == "behavior"  # JSON'da metin olarak
    assert Change.from_dict(data) == c
