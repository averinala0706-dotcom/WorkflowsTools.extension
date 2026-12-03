# -*- coding: utf-8 -*-
"""Универсальный поиск непромаркированных элементов на виде/листе по всем категориям модели (Read-Only)."""

from collections import defaultdict
from System.Collections.Generic import List
from Autodesk.Revit.DB import (
    BuiltInCategory,
    BuiltInParameter,
    CategoryType,
    ElementId,
    FilteredElementCollector,
    IndependentTag,
    SpatialElementTag,
    ViewSheet,
    ViewType,
)
from Autodesk.Revit.DB.Architecture import Room, RoomTag
from pyrevit import forms, revit, script

doc = revit.doc
uidoc = revit.uidoc
active_view = doc.ActiveView
output = script.get_output()

# Служебные категории, которые не маркируются как обычные элементы модели
EXCLUDED_BIC_IDS = set([
    int(BuiltInCategory.OST_RvtLinks),
    int(BuiltInCategory.OST_Cameras),
    int(BuiltInCategory.OST_Lines),
    int(BuiltInCategory.OST_SketchLines),
    int(BuiltInCategory.OST_RoomSeparationLines),
    int(BuiltInCategory.OST_AreaSchemeLines),
    int(BuiltInCategory.OST_Viewers),
    int(BuiltInCategory.OST_SectionBox),
    int(BuiltInCategory.OST_Elev),
    int(BuiltInCategory.OST_Grids),
    int(BuiltInCategory.OST_Levels),
    int(BuiltInCategory.OST_CLines),
    int(BuiltInCategory.OST_ProjectBasePoint),
    int(BuiltInCategory.OST_SharedBasePoint),
    int(BuiltInCategory.OST_Materials),
])

ROOMS_BIC_ID = int(BuiltInCategory.OST_Rooms)


def get_id_value(eid):
    """Возвращает числовой ID элемента (совместимо с Revit 2022-2023 и 2024-2026)."""
    return eid.Value if hasattr(eid, "Value") else eid.IntegerValue


def get_tagged_ids_in_view(view_id):
    """Возвращает множество ID всех элементов и помещений, промаркированных на виде."""
    tagged_ids = set()

    # Обычные марки (IndependentTag)
    tags = (
        FilteredElementCollector(doc, view_id)
        .OfClass(IndependentTag)
        .WhereElementIsNotElementType()
        .ToElements()
    )
    for tag in tags:
        if hasattr(tag, "GetTaggedLocalElementIds"):
            for eid in tag.GetTaggedLocalElementIds():
                if eid != ElementId.InvalidElementId:
                    tagged_ids.add(get_id_value(eid))
        elif hasattr(tag, "TaggedLocalElementId"):
            eid = tag.TaggedLocalElementId
            if eid != ElementId.InvalidElementId:
                tagged_ids.add(get_id_value(eid))

    # Марки помещений (RoomTag)
    spatial_tags = (
        FilteredElementCollector(doc, view_id)
        .OfClass(SpatialElementTag)
        .WhereElementIsNotElementType()
        .ToElements()
    )
    for stag in spatial_tags:
        if isinstance(stag, RoomTag) and stag.Room is not None:
            tagged_ids.add(get_id_value(stag.Room.Id))

    return tagged_ids


def get_element_label(el):
    """Возвращает читаемую пару (Семейство, Тип) для элемента."""
    if isinstance(el, Room):
        num = el.Number or u"-"
        name_p = el.get_Parameter(BuiltInParameter.ROOM_NAME)
        r_name = name_p.AsString() if name_p else el.Name
        return u"Помещение", u"{} ({})".format(r_name, num)

    type_id = el.GetTypeId()
    if type_id != ElementId.InvalidElementId:
        el_type = doc.GetElement(type_id)
        if el_type is not None:
            fam_name = getattr(el_type, "FamilyName", "") or ""
            type_param = el_type.get_Parameter(BuiltInParameter.SYMBOL_NAME_PARAM)
            type_name = type_param.AsString() if type_param else el_type.Name
            return fam_name, type_name or u"<Без имени>"
    return (el.Category.Name if el.Category else u"-"), (el.Name or u"-")


def pick_target_view():
    """Если открыт лист, предлагает выбрать один из размещенных на нем видов."""
    if not isinstance(active_view, ViewSheet):
        return active_view

    placed_views = []
    for vid in active_view.GetAllPlacedViews():
        v = doc.GetElement(vid)
        if v is not None and v.ViewType not in (ViewType.Legend, ViewType.Schedule, ViewType.DrawingSheet):
            placed_views.append(v)

    if not placed_views:
        forms.alert(
            u"На листе «{}» нет размещённых планов/разрезов для проверки.".format(active_view.Name),
            exitscript=True,
        )

    if len(placed_views) == 1:
        return placed_views[0]

    view_map = {u"{} ({})".format(v.Name, v.ViewType): v for v in placed_views}
    chosen = forms.SelectFromList.show(
        sorted(view_map.keys()),
        title=u"Открыт лист — выберите вид для проверки",
        button_name=u"Выбрать вид",
        multiselect=False,
    )
    if not chosen:
        script.exit()
    return view_map[chosen]


def collect_model_categories_in_view(view_id):
    """Динамически собирает все категории модели (и помещения), присутствующие на виде."""
    grouped = defaultdict(list)
    collector = (
        FilteredElementCollector(doc, view_id)
        .WhereElementIsNotElementType()
        .ToElements()
    )
    for el in collector:
        cat = el.Category
        if cat is None:
            continue
        cat_id = get_id_value(cat.Id)
        if cat_id in EXCLUDED_BIC_IDS:
            continue
        if cat.CategoryType == CategoryType.Model or cat_id == ROOMS_BIC_ID:
            grouped[cat.Name].append(el)
    return grouped


def main():
    if active_view is None or active_view.IsTemplate:
        forms.alert(u"Откройте обычный вид или лист, а не шаблон вида.", exitscript=True)

    target_view = pick_target_view()
    grouped = collect_model_categories_in_view(target_view.Id)

    if not grouped:
        forms.alert(
            u"На виде «{}» не найдено элементов модели.".format(target_view.Name),
            exitscript=True,
        )

    available = []
    elements_by_label = {}
    for cat_name in sorted(grouped.keys()):
        elems = grouped[cat_name]
        display = u"{} ({} шт.)".format(cat_name, len(elems))
        available.append(display)
        elements_by_label[display] = (cat_name, elems)

    selected = forms.SelectFromList.show(
        available,
        title=u"Вид: {} — выберите категории".format(target_view.Name),
        button_name=u"Проверить",
        multiselect=True,
    )
    if not selected:
        script.exit()

    tagged_ids = get_tagged_ids_in_view(target_view.Id)
    untagged_ids = []
    rows = []
    total_checked = 0

    for item in selected:
        cat_name, elems = elements_by_label[item]
        for el in elems:
            total_checked += 1
            if get_id_value(el.Id) not in tagged_ids:
                untagged_ids.append(el.Id)
                fam, typ = get_element_label(el)
                mark_p = el.get_Parameter(BuiltInParameter.ALL_MODEL_MARK)
                mark_val = mark_p.AsString() if mark_p and mark_p.HasValue else u""
                rows.append([
                    output.linkify(el.Id),
                    cat_name,
                    fam,
                    typ,
                    mark_val or u"—",
                ])

    output.print_md(u"### Проверка маркировки на виде: **{}**".format(target_view.Name))
    output.print_md(
        u"Проверено элементов: **{}** | Без марки: **{}**".format(total_checked, len(untagged_ids))
    )

    if untagged_ids:
        if not isinstance(active_view, ViewSheet):
            uidoc.Selection.SetElementIds(List[ElementId](untagged_ids))
        output.print_table(
            table_data=rows,
            columns=[u"ID", u"Категория", u"Семейство", u"Тип / Помещение", u"Параметр «Марка»"],
        )
        if isinstance(active_view, ViewSheet):
            output.print_md(u"> Открыт лист — нажми на кликабельный **ID** в таблице, чтобы перейти к элементу.")
        else:
            output.print_md(u"> Все найденные непромаркированные элементы **выделены на виде**.")
    else:
        if not isinstance(active_view, ViewSheet):
            uidoc.Selection.SetElementIds(List[ElementId]())
        output.print_md(u"**Отлично!** Все элементы выбранных категорий на этом виде промаркированы.")


if __name__ == "__main__":
    main()
