"""LLM gerektirmeyen hazır codemod şablonları.

Bazı değişiklikler o kadar düzenli ki LLM'e sormak hem gereksiz masraf hem gereksiz risk olur:

  ad değişikliği   aynı sınıfta yeni ad:   x.dict()  ->  x.model_dump()
                   (BaseModel.dict -> BaseModel.model_dump, Table.tometadata -> to_metadata)
  import taşıma    aynı ad, başka modül:   from pydantic.parse import load_file
                                           -> from pydantic.deprecated.parse import load_file
  bilinen geçiş    kütüphanenin geçiş rehberindeki kalıp (KNOWN): pydantic v1 `class Config:`
                   -> v2 `model_config = ConfigDict(...)` (bump-pydantic kıyasında bulundu)
  modül __all__    kaldırılmış `modül.__all__` -> `dir(modül)`'deki genel adlar
                   (SQLAlchemy 2.0; flask-sqlalchemy'de bütün testleri düşüren satır)

Şablonlar da LLM'in yazdığı codemod'larla AYNI biçimde Python kodu üretir ve aynı yoldan geçer
(güvenlik denetimi, ayrı süreç, kapsam denetimi, önbellek). Tek fark kodu kimin yazdığı.
"""

from __future__ import annotations

from dataclasses import dataclass

from ...models import Change, ChangeKind, Usage

TEMPLATE_VERSION = 2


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


CONFIG_DICT = '''\
class Codemod(TargetedTransformer):
    """pydantic v1 `class Config:` -> v2 `model_config = ConfigDict(...)` (hazır şablon:
    config_dict v{version}).

    Sadece düz atamalardan oluşan Config sınıfları dönüştürülür; anahtarlar pydantic 2 geçiş
    rehberine göre yeniden adlandırılır (orm_mode -> from_attributes ...), Extra.allow ->
    "allow". Metot, tip açıklaması, kaldırılmış bir anahtar (fields, getter_dict ...) veya
    projenin kendi anahtarını (pydantic'in tanımadığı) içeren Config'e dokunulmaz: elle (veya
    LLM ile) düzeltilmeli.
    """

    RENAMED = {{
        "allow_population_by_field_name": "populate_by_name",
        "anystr_lower": "str_to_lower",
        "anystr_strip_whitespace": "str_strip_whitespace",
        "anystr_upper": "str_to_upper",
        "keep_untouched": "ignored_types",
        "max_anystr_length": "str_max_length",
        "min_anystr_length": "str_min_length",
        "orm_mode": "from_attributes",
        "schema_extra": "json_schema_extra",
        "validate_all": "validate_default",
    }}
    INVERTED = {{"allow_mutation": "frozen"}}
    # pydantic 2'de geçerli anahtarlar (yeniden adlandırmadan sonra). Projenin kendi anahtarları
    # (ör. min_version) v2'de ConfigDict'e yazılınca tip hatası verir: o Config'e dokunulmaz.
    VALID = {{
        "alias_generator", "allow_inf_nan", "arbitrary_types_allowed", "extra", "frozen",
        "from_attributes", "ignored_types", "json_encoders", "json_schema_extra",
        "populate_by_name", "str_max_length", "str_min_length", "str_strip_whitespace",
        "str_to_lower", "str_to_upper", "title", "use_enum_values", "validate_assignment",
        "validate_default",
    }}
    REMOVED = {{
        "copy_on_model_validation", "error_msg_templates", "fields", "getter_dict",
        "json_dumps", "json_loads", "post_init_call", "smart_union",
        "underscore_attrs_are_private",
    }}

    def leave_ClassDef(self, original_node, updated_node):
        if original_node.name.value != "Config" or not self.is_target(original_node):
            return updated_node
        if original_node.bases or original_node.decorators:
            return updated_node
        pairs = []
        for index, statement in enumerate(updated_node.body.body):
            if not isinstance(statement, cst.SimpleStatementLine):
                return updated_node
            for small in statement.body:
                if isinstance(small, cst.Pass):
                    continue
                if index == 0 and isinstance(small, cst.Expr) and \\
                        isinstance(small.value, cst.SimpleString):
                    continue  # docstring
                if not isinstance(small, cst.Assign) or len(small.targets) != 1 or \\
                        not isinstance(small.targets[0].target, cst.Name):
                    return updated_node
                key = small.targets[0].target.value
                value = small.value
                if key in self.REMOVED:
                    return updated_node
                if key in self.INVERTED:
                    if not (isinstance(value, cst.Name) and value.value in ("True", "False")):
                        return updated_node
                    value = cst.Name("False" if value.value == "True" else "True")
                    key = self.INVERTED[key]
                key = self.RENAMED.get(key, key)
                if key not in self.VALID:
                    return updated_node
                if isinstance(value, cst.Attribute) and isinstance(value.value, cst.Name) and \\
                        value.value.value == "Extra":
                    value = cst.SimpleString('"' + value.attr.value + '"')
                    self.remove_import("pydantic", "Extra")
                pairs.append((key, value))
        self.add_import("pydantic", "ConfigDict")
        if len(pairs) <= 1:
            args = [cst.Arg(value=v, keyword=cst.Name(k), equal=cst.AssignEqual(
                whitespace_before=cst.SimpleWhitespace(""),
                whitespace_after=cst.SimpleWhitespace(""))) for k, v in pairs]
            call = cst.Call(func=cst.Name("ConfigDict"), args=args)
        else:
            line = cst.ParenthesizedWhitespace(indent=True,
                                               last_line=cst.SimpleWhitespace("    "))
            close = cst.ParenthesizedWhitespace(indent=True,
                                                last_line=cst.SimpleWhitespace(""))
            args = []
            for number, (k, v) in enumerate(pairs):
                last = number == len(pairs) - 1
                args.append(cst.Arg(
                    value=v.visit(_Indent()), keyword=cst.Name(k),
                    equal=cst.AssignEqual(whitespace_before=cst.SimpleWhitespace(""),
                                          whitespace_after=cst.SimpleWhitespace("")),
                    comma=cst.Comma(whitespace_after=close if last else line)))
            call = cst.Call(func=cst.Name("ConfigDict"), args=args,
                            whitespace_before_args=line)
        assign = cst.Assign(targets=[cst.AssignTarget(target=cst.Name("model_config"))],
                            value=call)
        return cst.SimpleStatementLine(body=[assign], leading_lines=updated_node.leading_lines)


class _Indent(cst.CSTTransformer):
    """Çok satırlı değer (ör. schema_extra sözlüğü) argüman olarak bir girinti içeri girer."""

    def leave_ParenthesizedWhitespace(self, original_node, updated_node):
        if not updated_node.indent:
            return updated_node
        return updated_node.with_changes(
            last_line=cst.SimpleWhitespace(updated_node.last_line.value + "    "))
'''

MODULE_ALL = '''\
class Codemod(TargetedTransformer):
    """modül.__all__ kaldırıldı -> genel adlar (hazır şablon: module_all v{version}).

    SQLAlchemy 2.0'da `sqlalchemy.__all__` ve `sqlalchemy.orm.__all__` kaldırıldı;
    flask-sqlalchemy gibi projeler bu listeyle modülün adlarını kopyalar. `X.__all__` ->
    modülün genel, alt modül olmayan adları:
        [_n for _n in dir(X) if not _n.startswith("_")
         and type(getattr(X, _n)).__name__ != "module"]
    Alt modüller hariç tutulur: __all__ onları içermezdi ve `engine` gibi bir alt modül adı,
    projedeki aynı adlı özelliği (flask-sqlalchemy: SQLAlchemy.engine) tetiklerdi.
    """

    def leave_Attribute(self, original_node, updated_node):
        if original_node.attr.value != "__all__" or not self.is_target(original_node):
            return updated_node
        module = updated_node.value
        name = cst.Name("_n")
        public = cst.UnaryOperation(operator=cst.Not(), expression=cst.Call(
            func=cst.Attribute(value=name, attr=cst.Name("startswith")),
            args=[cst.Arg(cst.SimpleString('"_"'))]))
        kind = cst.Attribute(value=cst.Call(func=cst.Name("type"), args=[cst.Arg(cst.Call(
            func=cst.Name("getattr"), args=[cst.Arg(module), cst.Arg(name)]))]),
            attr=cst.Name("__name__"))
        not_module = cst.Comparison(left=kind, comparisons=[cst.ComparisonTarget(
            operator=cst.NotEqual(), comparator=cst.SimpleString('"module"'))])
        return cst.ListComp(
            elt=name,
            for_in=cst.CompFor(
                target=name,
                iter=cst.Call(func=cst.Name("dir"), args=[cst.Arg(module)]),
                ifs=[cst.CompIf(test=cst.BooleanOperation(
                    left=public, operator=cst.And(), right=not_module))]))
'''

# Kütüphanenin geçiş rehberinden bilinen, ad/modül değişikliği olmayan kalıplar
KNOWN = {
    "pydantic.main.BaseModel.Config": ("config_dict", frozenset({"override"}), CONFIG_DICT),
}


def choose_template(change: Change) -> Template | None:
    """Bu değişiklik için hazır bir şablon var mı?"""
    if change.symbol in KNOWN:
        name, vias, code = KNOWN[change.symbol]
        return Template(name, vias, code.format(version=TEMPLATE_VERSION))
    if change.kind == ChangeKind.REMOVED and change.symbol.endswith(".__all__"):
        return Template("module_all", frozenset({"attribute", "reference"}),
                        MODULE_ALL.format(version=TEMPLATE_VERSION))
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
