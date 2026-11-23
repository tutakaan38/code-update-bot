"""LLM gerektirmeyen hazır codemod şablonları.

Bazı değişiklikler o kadar düzenli ki LLM'e sormak hem gereksiz masraf hem gereksiz risk olur:

  ad değişikliği   aynı sınıfta yeni ad:   x.dict()  ->  x.model_dump()
                   (BaseModel.dict -> BaseModel.model_dump, Table.tometadata -> to_metadata)
  import taşıma    aynı ad, başka modül:   from pydantic.parse import load_file
                                           -> from pydantic.deprecated.parse import load_file

Şablonlar da LLM'in yazdığı codemod'larla AYNI biçimde Python kodu üretir ve aynı yoldan geçer
(güvenlik denetimi, ayrı süreç, kapsam denetimi, önbellek). Tek fark kodu kimin yazdığı.
"""

from __future__ import annotations

from dataclasses import dataclass

from ...models import Change, ChangeKind, Usage

TEMPLATE_VERSION = 1


@dataclass
class Template:
    name: str  # "rename_member" | "move_import"
    vias: frozenset[str]  # bu şablonun düzeltebildiği kullanım türleri
    code: str


def _split(symbol: str) -> tuple[str, str]:
    parent, _, name = symbol.rpartition(".")
    return parent, name


def _is_class(path: str) -> bool:
    """'pydantic.main.BaseModel' -> True, 'pydantic.deprecated.parse' -> False (modül)."""
    return path.rpartition(".")[2][:1].isupper()


RENAME_MEMBER = '''\
class Codemod(TargetedTransformer):
    """{old} -> {new} (hazır şablon: rename_member v{version}).

    Sadece hedef konumlardaki öznitelik adı değişir; argümanlar olduğu gibi kalır.
    """

    OLD = {old_name!r}
    NEW = {new_name!r}

    def leave_Attribute(self, original_node, updated_node):
        if original_node.attr.value == self.OLD and self.is_target(original_node):
            return updated_node.with_changes(attr=cst.Name(self.NEW))
        return updated_node
'''

MOVE_IMPORT = '''\
class Codemod(TargetedTransformer):
    """{old} -> {new} (hazır şablon: move_import v{version}).

    Hedef konumdaki 'from ... import {name}' adı eski import satırından çıkarılır ve yeni
    modülden import edilir. Yerel ad korunur, kodun geri kalanı değişmez.
    """

    NAME = {name!r}
    NEW_MODULE = {new_module!r}

    def leave_ImportFrom(self, original_node, updated_node):
        if isinstance(original_node.names, cst.ImportStar):
            return updated_node
        keep = []
        moved = False
        for original, alias in zip(original_node.names, updated_node.names):
            if alias.name.value == self.NAME and self.is_target(original):
                local = alias.asname.name.value if alias.asname else None
                self.add_import(self.NEW_MODULE, self.NAME, local)
                moved = True
            else:
                keep.append(alias)
        if not moved:
            return updated_node
        if not keep:
            return cst.RemoveFromParent()
        last = keep[-1].with_changes(comma=cst.MaybeSentinel.DEFAULT)
        return updated_node.with_changes(names=[*keep[:-1], last])
'''


def choose_template(change: Change) -> Template | None:
    """Bu değişiklik için hazır bir şablon var mı?"""
    if change.kind not in (ChangeKind.RENAMED, ChangeKind.DEPRECATED) or not change.new_symbol:
        return None
    old_parent, old_name = _split(change.symbol)
    new_parent, new_name = _split(change.new_symbol)
    if not (old_name and new_name) or new_name.startswith("__"):
        return None

    same_owner = _is_class(old_parent) and _is_class(new_parent) and \
        old_parent.rpartition(".")[2] == new_parent.rpartition(".")[2]
    if same_owner and old_name != new_name:
        return Template("rename_member", frozenset({"call", "attribute", "reference"}),
                        RENAME_MEMBER.format(old=change.symbol, new=change.new_symbol,
                                             old_name=old_name, new_name=new_name,
                                             version=TEMPLATE_VERSION))
    if old_name == new_name and not _is_class(new_parent) and old_parent != new_parent:
        return Template("move_import", frozenset({"import"}),
                        MOVE_IMPORT.format(old=change.symbol, new=change.new_symbol,
                                           name=old_name, new_module=new_parent,
                                           version=TEMPLATE_VERSION))
    return None


def needs_no_change(change: Change, template: Template, usage: Usage) -> bool:
    """Şablonun kapsamadığı bir kullanım düzeltme gerektiriyor mu?

    move_import: 'from pydantic.parse import load_file' satırı taşınınca kodun geri kalanındaki
    load_file(...) çağrıları aynen çalışır (yerel ad aynı). Sadece tam yol yazılmışsa
    (pydantic.parse.load_file(...)) değişmesi gerekir.
    """
    if template.name != "move_import" or usage.via == "import":
        return False
    old_module = _split(change.symbol)[0]
    return f"{old_module}." not in usage.snippet
