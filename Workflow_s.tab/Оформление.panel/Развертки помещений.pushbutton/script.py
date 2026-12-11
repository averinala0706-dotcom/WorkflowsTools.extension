# -*- coding: utf-8 -*-
"""
pyRevit-скрипт для автоматического создания:
1. Плана-схемы развёрток с нумерацией углов (1, 2, ..., N по часовой стрелке)
2. Фасадов развёрток по каждой стене помещения (с точным разворотом и CropBox)
3. (Опционально) Листа и размещения видов на нём

Совместимость: Autodesk Revit 2022, 2023, 2024, 2025, 2026 (IronPython / CPython).
"""

import math
from pyrevit import revit, DB, forms, script

doc = revit.doc
uidoc = revit.uidoc
output = script.get_output()

MM_TO_FT = 1.0 / 304.8


def get_id_val(eid):
    """Безопасное получение числового ID для Revit 2022-2023 (.IntegerValue) и 2024-2026 (.Value)."""
    if hasattr(eid, "Value"):
        return eid.Value
    return eid.IntegerValue


def get_type_name(elem_type):
    """Безопасное получение имени типоразмера."""
    p = elem_type.get_Parameter(DB.BuiltInParameter.SYMBOL_NAME_PARAM)
    if p and p.AsString():
        return p.AsString()
    return getattr(elem_type, "Name", str(get_id_val(elem_type.Id)))


def signed_area_2d(pts):
    """Знаковая площадь 2D-многоугольника (>0: против часовой, <0: по часовой)."""
    area = 0.0
    n = len(pts)
    for i in range(n):
        p1 = pts[i]
        p2 = pts[(i + 1) % n]
        area += (p1.X * p2.Y - p2.X * p1.Y)
    return 0.5 * area


def simplify_short_segments(pts, min_ft):
    """Удаляет сегменты короче min_ft, продлевая соседние стены до пересечения/проекции без диагональных срезов."""
    pts = list(pts)
    while len(pts) > 3:
        n = len(pts)
        min_i = -1
        min_d = 1e9
        for i in range(n):
            d = pts[i].DistanceTo(pts[(i + 1) % n])
            if d < min_d:
                min_d = d
                min_i = i
        if min_d >= min_ft:
            break

        i1 = min_i
        i2 = (min_i + 1) % n
        i0 = (min_i - 1) % n
        i3 = (min_i + 2) % n
        p0, p1, p2, p3 = pts[i0], pts[i1], pts[i2], pts[i3]
        vp = p1 - p0
        vn = p3 - p2
        lp = vp.GetLength()
        ln = vn.GetLength()

        if lp < 1e-6 or ln < 1e-6:
            del pts[i2]
            continue

        cross = vp.X * vn.Y - vp.Y * vn.X
        if abs(cross) / (lp * ln) > 0.05:
            t = ((p2.X - p0.X) * vn.Y - (p2.Y - p0.Y) * vn.X) / cross
            pint = DB.XYZ(p0.X + vp.X * t, p0.Y + vp.Y * t, 0.0)
            if pint.DistanceTo(p1) < 4.0 * min_ft and pint.DistanceTo(p2) < 4.0 * min_ft:
                pts[i1] = pint
                del pts[i2]
            else:
                del pts[i2]
        else:
            if n <= 4:
                del pts[i2]
                continue
            if lp >= ln:
                dp = vp.Normalize()
                proj = (p3 - p0).DotProduct(dp)
                pts[i3] = DB.XYZ(p0.X + dp.X * proj, p0.Y + dp.Y * proj, 0.0)
            else:
                dn = vn.Normalize()
                proj = (p0 - p2).DotProduct(dn)
                pts[i0] = DB.XYZ(p2.X + dn.X * proj, p2.Y + dn.Y * proj, 0.0)
            for idx in sorted([i1, i2], reverse=True):
                del pts[idx]
    return pts


def extract_clean_room_polygon(room, min_wall_mm=300.0):
    """
    Извлекает внешний контур помещения, склеивает коллинеарные сегменты,
    отсекает микро-выступы и приводит обход к направлению по часовой стрелке.
    Возвращает (pts_cw, warnings_list).
    """
    warns = []
    opts = DB.SpatialElementBoundaryOptions()
    loops = room.GetBoundarySegments(opts)
    if not loops or len(loops) == 0:
        return [], ["Не найден контур границ помещения."]

    raw_segs = []
    has_arcs = False
    for seg in loops[0]:
        curve = seg.GetCurve()
        if not isinstance(curve, DB.Line):
            has_arcs = True
        p0 = curve.GetEndPoint(0)
        p1 = curve.GetEndPoint(1)
        if p0.DistanceTo(p1) * 304.8 < 30.0:
            continue
        raw_segs.append((DB.XYZ(p0.X, p0.Y, 0.0), DB.XYZ(p1.X, p1.Y, 0.0)))

    if has_arcs:
        warns.append("Обнаружены криволинейные/дуговые стены — аппроксимированы хордами.")

    if len(raw_segs) < 3:
        return [], warns + ["Менее 3 валидных сегментов контура."]

    # 1. Склеиваем коллинеарные последовательные сегменты
    merged = []
    for p0, p1 in raw_segs:
        if merged:
            prev_p0, prev_p1 = merged[-1]
            d1 = (prev_p1 - prev_p0).Normalize()
            d2 = (p1 - p0).Normalize()
            if d1.DotProduct(d2) > 0.999 and prev_p1.DistanceTo(p0) < 0.25:
                merged[-1] = (prev_p0, p1)
                continue
        merged.append((p0, p1))

    # Проверяем стык последнего и первого сегмента
    if len(merged) > 2:
        f_p0, f_p1 = merged[0]
        l_p0, l_p1 = merged[-1]
        if (l_p1 - l_p0).Normalize().DotProduct((f_p1 - f_p0).Normalize()) > 0.999 and l_p1.DistanceTo(f_p0) < 0.25:
            merged[0] = (l_p0, f_p1)
            merged.pop()

    # 2. Собираем вершины и отфильтровываем слишком короткие стены (< min_wall_mm) без срезания углов
    pts = [seg[0] for seg in merged]
    min_ft = min_wall_mm * MM_TO_FT
    pts = simplify_short_segments(pts, min_ft)

    if len(pts) < 3:
        return [], warns + ["После упрощения осталось менее 3 углов."]

    # 3. Приводим обход к направлению ПО ЧАСОВОЙ СТРЕЛКЕ (signed_area < 0)
    if signed_area_2d(pts) > 0:
        pts.reverse()

    return pts, warns


def collect_all_floor_bboxes():
    """Собирает 3D BoundingBox перекрытий и их толщину (текущая модель + связи)."""
    bboxes = []
    for fl in DB.FilteredElementCollector(doc).OfCategory(DB.BuiltInCategory.OST_Floors).WhereElementIsNotElementType():
        bb = fl.get_BoundingBox(None)
        if bb:
            p_th = fl.get_Parameter(DB.BuiltInParameter.FLOOR_ATTR_THICKNESS_PARAM)
            th = p_th.AsDouble() if (p_th and p_th.AsDouble() > 0) else (bb.Max.Z - bb.Min.Z)
            bboxes.append((bb.Min.X, bb.Min.Y, bb.Min.Z, bb.Max.X, bb.Max.Y, bb.Max.Z, th))

    for lnk in DB.FilteredElementCollector(doc).OfClass(DB.RevitLinkInstance):
        ldoc = lnk.GetLinkDocument()
        if not ldoc:
            continue
        tr = lnk.GetTotalTransform()
        for fl in DB.FilteredElementCollector(ldoc).OfCategory(DB.BuiltInCategory.OST_Floors).WhereElementIsNotElementType():
            bb = fl.get_BoundingBox(None)
            if not bb:
                continue
            p_th = fl.get_Parameter(DB.BuiltInParameter.FLOOR_ATTR_THICKNESS_PARAM)
            th = p_th.AsDouble() if (p_th and p_th.AsDouble() > 0) else (bb.Max.Z - bb.Min.Z)
            p1 = tr.OfPoint(bb.Min)
            p2 = tr.OfPoint(bb.Max)
            bboxes.append((
                min(p1.X, p2.X), min(p1.Y, p2.Y), min(p1.Z, p2.Z),
                max(p1.X, p2.X), max(p1.Y, p2.Y), max(p1.Z, p2.Z),
                th
            ))
    return bboxes


def find_any_3d_view():
    """Ищет любой нешаблонный 3D-вид для ReferenceIntersector."""
    views_3d = [
        v for v in DB.FilteredElementCollector(doc).OfClass(DB.View3D)
        if not v.IsTemplate
    ]
    return views_3d[0] if views_3d else None


def raycast_floors_at_point(view3d, cx, cy, z_base):
    """Пускает вертикальные лучи вниз и вверх в точке (cx, cy), возвращая (low_min_z, low_max_z, up_min_z, up_max_z)."""
    fl_filter = DB.ElementCategoryFilter(DB.BuiltInCategory.OST_Floors)
    ri = DB.ReferenceIntersector(fl_filter, DB.FindReferenceTarget.Face, view3d)
    ri.FindReferencesInRevitLinks = True

    origin = DB.XYZ(cx, cy, z_base + 1.5)
    hits_down = ri.Find(origin, -DB.XYZ.BasisZ)
    low_zs = []
    for h in hits_down:
        z = h.GetReference().GlobalPoint.Z
        if z_base - 1200.0 * MM_TO_FT <= z <= z_base + 500.0 * MM_TO_FT:
            low_zs.append(z)

    hits_up = ri.Find(origin, DB.XYZ.BasisZ)
    up_zs_raw = []
    for h in hits_up:
        z = h.GetReference().GlobalPoint.Z
        if z_base + 1800.0 * MM_TO_FT <= z <= z_base + 8000.0 * MM_TO_FT:
            up_zs_raw.append(z)

    low_min = min(low_zs) if low_zs else None
    low_max = max(low_zs) if low_zs else None

    up_min = None
    up_max = None
    if up_zs_raw:
        first_up = min(up_zs_raw)
        up_group = [z for z in up_zs_raw if z <= first_up + 1000.0 * MM_TO_FT]
        up_min = min(up_group)
        up_max = max(up_group)

    return low_min, low_max, up_min, up_max


def compute_z_bounds(room, z_base, pts, height_mode, floor_bboxes, custom_bot_mm=0.0, custom_top_mm=4000.0):
    """Вычисляет (z_bot, z_top, warn_msg) по выбранному режиму границ."""
    room_h = room.get_Parameter(DB.BuiltInParameter.ROOM_HEIGHT)
    h_ft = room_h.AsDouble() if (room_h and room_h.AsDouble() > 1.0) else (4200.0 * MM_TO_FT)
    def_bot = z_base - 50.0 * MM_TO_FT
    def_top = z_base + h_ft + 100.0 * MM_TO_FT

    if height_mode.startswith("1."):
        return def_bot, def_top, None

    if height_mode.startswith("2."):
        return z_base - abs(custom_bot_mm) * MM_TO_FT, z_base + custom_top_mm * MM_TO_FT, None

    cx = sum(p.X for p in pts) / float(len(pts))
    cy = sum(p.Y for p in pts) / float(len(pts))

    low_min_z = low_max_z = up_min_z = up_max_z = None
    v3d = find_any_3d_view()
    if v3d is not None:
        try:
            low_min_z, low_max_z, up_min_z, up_max_z = raycast_floors_at_point(v3d, cx, cy, z_base)
        except Exception:
            pass

    tol = 0.5
    covering = [b for b in floor_bboxes if (b[0] - tol <= cx <= b[3] + tol) and (b[1] - tol <= cy <= b[4] + tol)]
    warns = []

    if low_min_z is None or low_max_z is None:
        low_floors = [b for b in covering if (z_base - 500.0 * MM_TO_FT <= b[5] <= z_base + 500.0 * MM_TO_FT)]
        if low_floors:
            best_low = min(low_floors, key=lambda b: b[5] - b[6])
            low_max_z = max(b[5] for b in low_floors)
            low_min_z = best_low[5] - best_low[6]
        else:
            low_max_z = z_base
            warns.append("нижнее перекрытие не найдено — низ взят по уровню")

    if up_min_z is None or up_max_z is None:
        up_floors = [b for b in covering if (z_base + 1800.0 * MM_TO_FT <= b[2] <= z_base + 8000.0 * MM_TO_FT)]
        if up_floors:
            up_floor = min(up_floors, key=lambda b: b[2])
            up_min_z = up_floor[2]
        else:
            up_min_z = def_top
            warns.append("верхнее перекрытие не найдено — верх взят по высоте помещения")

    z_bot, z_top = low_max_z, up_min_z
    if z_top <= z_bot + 1.0:
        return def_bot, def_top, "некорректные границы перекрытий — использована высота помещения"

    return z_bot, z_top, (", ".join(warns) if warns else None)


def set_bip_safe(elem, bip, value):
    p = elem.get_Parameter(bip)
    if p and not p.IsReadOnly:
        try:
            p.Set(value)
            return True
        except Exception:
            pass
    return False


def get_or_create_razvertki_text_type():
    """Находит или создаёт типоразмер текста 'Нумерация разверток (2.5 мм красный)'."""
    target_name = u"Нумерация разверток (2.5 мм красный)"
    text_types = list(DB.FilteredElementCollector(doc).OfClass(DB.TextNoteType))
    for tt in text_types:
        if get_type_name(tt) == target_name:
            return tt.Id

    if not text_types:
        return DB.ElementId.InvalidElementId

    t_txt = DB.Transaction(doc, u"Создать тип текста для нумерации разверток")
    try:
        t_txt.Start()
        new_tt = text_types[0].Duplicate(target_name)
        set_bip_safe(new_tt, DB.BuiltInParameter.LINE_COLOR, 255)                 # Красный RGB(255,0,0)
        set_bip_safe(new_tt, DB.BuiltInParameter.LINE_PEN, 1)                     # Вес линий 1
        set_bip_safe(new_tt, DB.BuiltInParameter.TEXT_BACKGROUND, 1)              # Прозрачный
        set_bip_safe(new_tt, DB.BuiltInParameter.TEXT_BOX_VISIBILITY, 0)          # Без границы
        set_bip_safe(new_tt, DB.BuiltInParameter.LEADER_OFFSET_SHEET, 0.0)        # Смещение 0 мм
        set_bip_safe(new_tt, DB.BuiltInParameter.TEXT_FONT, "GOST Common")        # Шрифт
        set_bip_safe(new_tt, DB.BuiltInParameter.TEXT_SIZE, 2.5 * MM_TO_FT)       # 2.5 мм
        set_bip_safe(new_tt, DB.BuiltInParameter.TEXT_TAB_SIZE, 4.0 * MM_TO_FT)   # Отступ 4.0 мм
        set_bip_safe(new_tt, DB.BuiltInParameter.TEXT_STYLE_BOLD, 0)
        set_bip_safe(new_tt, DB.BuiltInParameter.TEXT_STYLE_ITALIC, 0)
        set_bip_safe(new_tt, DB.BuiltInParameter.TEXT_STYLE_UNDERLINE, 0)
        set_bip_safe(new_tt, DB.BuiltInParameter.TEXT_WIDTH_SCALE, 0.9)           # Коэф. ширины 0.9
        set_bip_safe(new_tt, DB.BuiltInParameter.LEADER_ARROWHEAD, DB.ElementId.InvalidElementId)

        t_txt.Commit()
        return new_tt.Id
    except Exception:
        if t_txt.HasStarted():
            t_txt.RollBack()
        return text_types[0].Id


def get_floor_plan_vft_id(active_view):
    """Возвращает ViewFamilyTypeId для FloorPlan (с активного вида или первый доступный)."""
    if active_view.ViewType == DB.ViewType.FloorPlan:
        return active_view.GetTypeId()
    for vft in DB.FilteredElementCollector(doc).OfClass(DB.ViewFamilyType):
        if vft.ViewFamily == DB.ViewFamily.FloorPlan:
            return vft.Id
    return active_view.GetTypeId()


def get_sheet_bounds(sheet):
    """Определяет границы рамки основной надписи на листе (min_x, min_y, max_x, max_y)."""
    tb = (
        DB.FilteredElementCollector(doc, sheet.Id)
        .OfCategory(DB.BuiltInCategory.OST_TitleBlocks)
        .WhereElementIsNotElementType()
        .FirstElement()
    )
    if tb:
        bb = tb.get_BoundingBox(sheet)
        if bb:
            return bb.Min.X, bb.Min.Y, bb.Max.X, bb.Max.Y
    # Запасной контур для A3 по ГОСТ, если рамка не найдена
    return -1.38, 0.0, 0.0, 0.97


def move_viewport_label_to_top_left(vp, gap_mm=3.0):
    """Переносит заголовок видового экрана в левый верхний угол (над видом)."""
    if not hasattr(vp, "LabelOffset"):
        return
    box = vp.GetBoxOutline()
    if box is None:
        return
    lbl = vp.GetLabelOutline()
    gap_ft = gap_mm * MM_TO_FT
    if lbl is not None and (
        (lbl.MaximumPoint.X - lbl.MinimumPoint.X) > 1e-5
        or (lbl.MaximumPoint.Y - lbl.MinimumPoint.Y) > 1e-5
    ):
        dx = box.MinimumPoint.X - lbl.MinimumPoint.X
        dy = (box.MaximumPoint.Y + gap_ft) - lbl.MinimumPoint.Y
        cur = vp.LabelOffset
        vp.LabelOffset = DB.XYZ(cur.X + dx, cur.Y + dy, cur.Z)
    else:
        # Запасной расчёт, если GetLabelOutline() ещё не вычислен до открытия листа
        box_h = box.MaximumPoint.Y - box.MinimumPoint.Y
        vp.LabelOffset = DB.XYZ(0.0, box_h + gap_ft, 0.0)


def pick_elevation_slot_and_angle(look_dir):
    """Выбирает ближайший слот ElevationMarker (0..3) и угол поворота в пределах [-45, +45] град."""
    target = math.atan2(look_dir.Y, look_dir.X)
    slots = (
        (0, math.pi),
        (1, math.pi / 2.0),
        (2, 0.0),
        (3, -math.pi / 2.0),
    )
    best_slot = 1
    best_delta = 0.0
    best_abs = 1e9
    for slot_idx, base_ang in slots:
        d = target - base_ang
        while d > math.pi:
            d -= 2.0 * math.pi
        while d < -math.pi:
            d += 2.0 * math.pi
        if abs(d) < best_abs:
            best_abs = abs(d)
            best_delta = d
            best_slot = slot_idx
    return best_slot, best_delta


def main():
    active_view = doc.ActiveView
    if not isinstance(active_view, DB.ViewPlan):
        forms.alert(
            "Активный вид должен быть планом этажа (ViewPlan).\n"
            "Откройте нужный план этажа и запустите скрипт повторно.",
            title="Развертки помещений",
            exitscript=True,
        )

    # 1. Помещения на активном виде
    rooms_on_view = (
        DB.FilteredElementCollector(doc, active_view.Id)
        .OfCategory(DB.BuiltInCategory.OST_Rooms)
        .WhereElementIsNotElementType()
        .ToElements()
    )
    if not rooms_on_view:
        forms.alert(
            "На активном виде не найдено помещений (в текущей модели).\n"
            "Убедитесь, что категория 'Помещения' видна и помещения находятся в этом файле, а не в связи.",
            title="Развертки помещений",
            exitscript=True,
        )

    room_items = []
    room_map = {}
    for r in sorted(rooms_on_view, key=lambda x: (x.Number or "", get_id_val(x.Id))):
        r_num = r.Number or "б/н"
        p_name = r.get_Parameter(DB.BuiltInParameter.ROOM_NAME)
        r_name = p_name.AsString() if p_name else ""
        area_m2 = r.Area * 0.092903
        status = "" if r.Area > 0 else " [НЕ ЗАМКНУТО / 0 м²]"
        label = u"{} — {} ({:.1f} м²){}".format(r_num, r_name, area_m2, status)
        if label in room_map:
            label = u"{} [ID:{}]".format(label, get_id_val(r.Id))
        room_items.append(label)
        room_map[label] = r

    selected_room_labels = forms.SelectFromList.show(
        room_items,
        title="1/5. Выберите помещения на текущем виде",
        multiselect=True,
        button_name="Далее",
    )
    if not selected_room_labels:
        script.exit()
    selected_rooms = [room_map[lbl] for lbl in selected_room_labels]

    # 2. Типы фасадов (Elevation)
    vft_elevs = [
        vft for vft in DB.FilteredElementCollector(doc).OfClass(DB.ViewFamilyType)
        if vft.ViewFamily == DB.ViewFamily.Elevation
    ]
    if not vft_elevs:
        forms.alert("В проекте не найдено ни одного типоразмера фасадов!", exitscript=True)

    elev_type_map = {get_type_name(vft): vft for vft in vft_elevs}
    sel_elev_type_name = forms.SelectFromList.show(
        sorted(elev_type_map.keys()),
        title="2/5. Выберите тип марки/вида фасада",
        multiselect=False,
        button_name="Далее",
    )
    if not sel_elev_type_name:
        script.exit()
    elev_vft = elev_type_map[sel_elev_type_name]

    plan_vft_id = get_floor_plan_vft_id(active_view)

    # 3. Шаблоны видов для планов этажей
    all_views = list(DB.FilteredElementCollector(doc).OfClass(DB.View))
    plan_templates = {
        v.Name: v for v in all_views
        if v.IsTemplate and v.ViewType == DB.ViewType.FloorPlan
    }
    plan_tmpl_choices = ["<Без шаблона>"] + sorted(plan_templates.keys())
    sel_plan_tmpl_name = forms.SelectFromList.show(
        plan_tmpl_choices,
        title="3/5. Выберите шаблон для «План-схема разверток»",
        multiselect=False,
        button_name="Далее",
    )
    if not sel_plan_tmpl_name:
        script.exit()
    plan_tmpl = plan_templates.get(sel_plan_tmpl_name)

    # 4. Шаблоны видов для фасадов
    elev_templates = {
        v.Name: v for v in all_views
        if v.IsTemplate and v.ViewType == DB.ViewType.Elevation
    }
    elev_tmpl_choices = ["<Без шаблона>"] + sorted(elev_templates.keys())
    sel_elev_tmpl_name = forms.SelectFromList.show(
        elev_tmpl_choices,
        title="4/5. Выберите шаблон для фасадов развёрток",
        multiselect=False,
        button_name="Далее",
    )
    if not sel_elev_tmpl_name:
        script.exit()
    elev_tmpl = elev_templates.get(sel_elev_tmpl_name)

    # 5. Границы верх/низ развёрток
    height_choices = [
        "1. По высоте помещения",
        "2. Смещение от уровня этажа (в мм: вниз / вверх)",
        "3. По перекрытиям: верх нижнего — низ верхнего",
    ]
    height_mode = forms.SelectFromList.show(
        height_choices,
        title="5/5. Выберите границы обрезки по высоте (верх/низ)",
        multiselect=False,
        button_name="Создать",
    )
    if not height_mode:
        script.exit()

    custom_bot_mm = 0.0
    custom_top_mm = 4000.0
    if height_mode.startswith("2."):
        s_bot = forms.ask_for_string(
            default="300",
            prompt="Смещение ВНИЗ от уровня чистого пола (в мм, например 300):",
            title="Нижняя граница развёрток",
        )
        if s_bot is None:
            script.exit()
        s_top = forms.ask_for_string(
            default="3600",
            prompt="Смещение ВВЕРХ от уровня чистого пола (в мм, например 3600):",
            title="Верхняя граница развёрток",
        )
        if s_top is None:
            script.exit()
        try:
            custom_bot_mm = float(s_bot.replace(",", ".").strip())
            custom_top_mm = float(s_top.replace(",", ".").strip())
        except Exception:
            forms.alert("Введено некорректное число для смещения!", exitscript=True)

    floor_bboxes = collect_all_floor_bboxes() if height_mode.startswith("3.") else []

    # Опция создания листов
    create_sheets = forms.alert(
        "Создать также листы и вынести на них планы и развёртки?",
        title="Создание листов",
        yes=True,
        no=True,
    )
    titleblock_id = DB.ElementId.InvalidElementId
    vp_type_id = DB.ElementId.InvalidElementId
    if create_sheets:
        tbs = list(
            DB.FilteredElementCollector(doc)
            .OfCategory(DB.BuiltInCategory.OST_TitleBlocks)
            .WhereElementIsElementType()
        )
        if tbs:
            tb_map = {
                u"{}: {}".format(tb.FamilyName, get_type_name(tb)): tb.Id
                for tb in tbs
            }
            sel_tb = forms.SelectFromList.show(
                sorted(tb_map.keys()),
                title="Выберите основную надпись (штамп) для новых листов",
                multiselect=False,
            )
            if sel_tb:
                titleblock_id = tb_map[sel_tb]
            else:
                create_sheets = False
        else:
            create_sheets = False

        if create_sheets:
            vp_type_map = {}
            for et in DB.FilteredElementCollector(doc).OfClass(DB.ElementType):
                if et.FamilyName in (u"Видовой экран", u"Viewport"):
                    vp_type_map[get_type_name(et)] = et.Id

            if len(vp_type_map) > 1:
                sel_vp = forms.SelectFromList.show(
                    sorted(vp_type_map.keys()),
                    title="Выберите тип заголовка видового экрана на листе",
                    multiselect=False,
                )
                if sel_vp:
                    vp_type_id = vp_type_map[sel_vp]
            elif len(vp_type_map) == 1:
                vp_type_id = list(vp_type_map.values())[0]

    text_type_id = get_or_create_razvertki_text_type()

    existing_view_names = {v.Name for v in all_views if not v.IsTemplate and v.ViewType != DB.ViewType.DrawingSheet}
    existing_sheet_nums = {v.SheetNumber for v in all_views if isinstance(v, DB.ViewSheet)}

    level_id = active_view.GenLevel.Id if active_view.GenLevel else None

    report_ok = []
    report_warn = []

    for room in selected_rooms:
        r_num = (room.Number or "б_н").strip()
        r_lvl_id = room.LevelId if get_id_val(room.LevelId) > 0 else level_id
        if not r_lvl_id:
            report_warn.append(u"Пом. {}: не удалось определить уровень — пропущено.".format(r_num))
            continue

        if room.Area <= 0:
            report_warn.append(u"Пом. {}: площадь = 0 (помещение не замкнуто или не размещено) — пропущено.".format(r_num))
            continue

        pts, poly_warns = extract_clean_room_polygon(room, min_wall_mm=300.0)
        for pw in poly_warns:
            report_warn.append(u"Пом. {}: {}".format(r_num, pw))
        if len(pts) < 3:
            continue

        r_lvl = doc.GetElement(r_lvl_id)
        z_base = r_lvl.Elevation if r_lvl else 0.0
        z_bot, z_top, z_warn = compute_z_bounds(
            room, z_base, pts, height_mode, floor_bboxes, custom_bot_mm, custom_top_mm
        )
        if z_warn:
            report_warn.append(u"Пом. {}: {}".format(r_num, z_warn))

        plan_name = u"План-схема_Развертки пом.{}".format(r_num)
        if plan_name in existing_view_names:
            report_warn.append(
                u"Пом. {}: план '{}' уже существует! Новые виды не созданы во избежание дубликатов.".format(
                    r_num, plan_name
                )
            )
            continue

        elev_conflicts = []
        for i in range(len(pts)):
            nxt = (i + 1) % len(pts)
            ename = u"Пом.{}_{}-{}".format(r_num, i + 1, nxt + 1)
            if ename in existing_view_names:
                elev_conflicts.append(ename)
        if elev_conflicts:
            report_warn.append(
                u"Пом. {}: фасады уже существуют ({}) — помещение пропущено.".format(
                    r_num, ", ".join(elev_conflicts)
                )
            )
            continue

        t = DB.Transaction(doc, u"Развертки пом.{}".format(r_num))
        try:
            t.Start()

            # 1. Создание плана-схемы
            plan = DB.ViewPlan.Create(doc, plan_vft_id, r_lvl_id)
            plan.Name = plan_name
            existing_view_names.add(plan_name)
            if plan_tmpl:
                plan.ViewTemplateId = plan_tmpl.Id

            xs = [p.X for p in pts]
            ys = [p.Y for p in pts]
            pad_plan = 2.5
            p_crop = plan.CropBox
            p_crop.Min = DB.XYZ(min(xs) - pad_plan, min(ys) - pad_plan, p_crop.Min.Z)
            p_crop.Max = DB.XYZ(max(xs) + pad_plan, max(ys) + pad_plan, p_crop.Max.Z)
            plan.CropBox = p_crop
            plan.CropBoxActive = True
            plan.CropBoxVisible = True

            # 2. Нумерация углов на плане
            if text_type_id != DB.ElementId.InvalidElementId:
                t_opts = DB.TextNoteOptions(text_type_id)
                t_opts.HorizontalAlignment = DB.HorizontalTextAlignment.Center
                t_opts.VerticalAlignment = DB.VerticalTextAlignment.Middle
                for i in range(len(pts)):
                    p_prev = pts[(i - 1) % len(pts)]
                    p_curr = pts[i]
                    p_next = pts[(i + 1) % len(pts)]
                    d1 = (p_curr - p_prev).Normalize()
                    d2 = (p_next - p_curr).Normalize()
                    n1 = DB.XYZ(-d1.Y, d1.X, 0.0)
                    n2 = DB.XYZ(-d2.Y, d2.X, 0.0)
                    bis = n1 + n2
                    bis = n1 if bis.GetLength() < 0.01 else bis.Normalize()
                    txt_pt = p_curr - bis * (180.0 * MM_TO_FT)
                    DB.TextNote.Create(doc, plan.Id, txt_pt, str(i + 1), t_opts)

            # 3. Создание фасадов по каждой стене
            created_elevs = []
            for i in range(len(pts)):
                nxt = (i + 1) % len(pts)
                a = pts[i]
                b = pts[nxt]
                wall_dir = (b - a).Normalize()
                look_dir = DB.XYZ(-wall_dir.Y, wall_dir.X, 0.0)
                mid = (a + b) * 0.5
                origin = DB.XYZ(mid.X - look_dir.X * 1.5, mid.Y - look_dir.Y * 1.5, z_base + 0.1)

                slot_idx, angle = pick_elevation_slot_and_angle(look_dir)
                marker = DB.ElevationMarker.CreateElevationMarker(doc, elev_vft.Id, origin, 50)
                elev = marker.CreateElevation(doc, plan.Id, slot_idx)
                if abs(angle) > 1e-4:
                    axis = DB.Line.CreateBound(origin, origin + DB.XYZ.BasisZ)
                    DB.ElementTransformUtils.RotateElement(doc, marker.Id, axis, angle)

                # Обязательная регенерация, чтобы CropBox.Transform обновился после поворота маркера
                doc.Regenerate()

                # Защита от причуд Revit API при повороте ElevationMarker: проверяем направление взгляда
                if elev.ViewDirection.DotProduct(look_dir) > 0:
                    axis = DB.Line.CreateBound(origin, origin + DB.XYZ.BasisZ)
                    DB.ElementTransformUtils.RotateElement(doc, marker.Id, axis, math.pi / 2.0)
                    DB.ElementTransformUtils.RotateElement(doc, marker.Id, axis, math.pi / 2.0)
                    doc.Regenerate()

                if elev_tmpl:
                    elev.ViewTemplateId = elev_tmpl.Id

                suffix = u"{}-{}".format(i + 1, nxt + 1)
                ename = u"Пом.{}_{}".format(r_num, suffix)
                elev.Name = ename
                existing_view_names.add(ename)

                p_desc = elev.get_Parameter(DB.BuiltInParameter.VIEW_DESCRIPTION)
                if p_desc and not p_desc.IsReadOnly:
                    p_desc.Set(suffix)

                cb = elev.CropBox
                inv = cb.Transform.Inverse
                w1 = inv.OfPoint(DB.XYZ(a.X, a.Y, z_bot))
                w2 = inv.OfPoint(DB.XYZ(b.X, b.Y, z_top))
                pad_side = 150.0 * MM_TO_FT
                cb.Min = DB.XYZ(min(w1.X, w2.X) - pad_side, min(w1.Y, w2.Y), cb.Min.Z)
                cb.Max = DB.XYZ(max(w1.X, w2.X) + pad_side, max(w1.Y, w2.Y), cb.Max.Z)
                elev.CropBox = cb
                elev.CropBoxActive = True
                elev.CropBoxVisible = True

                p_far = elev.get_Parameter(DB.BuiltInParameter.VIEWER_BOUND_OFFSET_FAR)
                if p_far and not p_far.IsReadOnly:
                    p_far.Set(6.0)

                created_elevs.append(elev)

            # 4. Создание листа (опционально) с привязкой к реальной рамке основной надписи
            sheet_info = ""
            if create_sheets and titleblock_id != DB.ElementId.InvalidElementId:
                sheet = DB.ViewSheet.Create(doc, titleblock_id)
                sheet.Name = u"Развертки пом.{}".format(r_num)
                base_num = u"Р-{}".format(r_num)
                s_num = base_num
                idx = 1
                while s_num in existing_sheet_nums:
                    s_num = u"{}.{}".format(base_num, idx)
                    idx += 1
                sheet.SheetNumber = s_num
                existing_sheet_nums.add(s_num)

                doc.Regenerate()
                s_min_x, s_min_y, _, s_max_y = get_sheet_bounds(sheet)
                margin_x = s_min_x + 25.0 * MM_TO_FT
                top_y = s_max_y - 20.0 * MM_TO_FT
                bot_y = s_min_y + 25.0 * MM_TO_FT

                vp_plan = DB.Viewport.Create(doc, sheet.Id, plan.Id, DB.XYZ(margin_x, bot_y, 0.0))
                if vp_type_id != DB.ElementId.InvalidElementId:
                    vp_plan.ChangeTypeId(vp_type_id)
                p_det = vp_plan.get_Parameter(DB.BuiltInParameter.VIEWPORT_DETAIL_NUMBER)
                if p_det and not p_det.IsReadOnly:
                    p_det.Set("1")
                doc.Regenerate()
                p_out = vp_plan.GetBoxOutline()
                DB.ElementTransformUtils.MoveElement(
                    doc, vp_plan.Id, DB.XYZ(margin_x - p_out.MinimumPoint.X, bot_y - p_out.MinimumPoint.Y, 0.0)
                )
                doc.Regenerate()
                move_viewport_label_to_top_left(vp_plan)

                curr_x = margin_x
                gap_ft = 25.0 * MM_TO_FT
                for j, ev in enumerate(created_elevs):
                    vp = DB.Viewport.Create(doc, sheet.Id, ev.Id, DB.XYZ(curr_x, top_y, 0.0))
                    if vp_type_id != DB.ElementId.InvalidElementId:
                        vp.ChangeTypeId(vp_type_id)
                    p_edet = vp.get_Parameter(DB.BuiltInParameter.VIEWPORT_DETAIL_NUMBER)
                    if p_edet and not p_edet.IsReadOnly:
                        p_edet.Set(str(j + 2))
                    doc.Regenerate()
                    outline = vp.GetBoxOutline()
                    vp_w = outline.MaximumPoint.X - outline.MinimumPoint.X
                    shift_x = curr_x - outline.MinimumPoint.X
                    shift_y = top_y - outline.MaximumPoint.Y
                    if abs(shift_x) > 1e-4 or abs(shift_y) > 1e-4:
                        DB.ElementTransformUtils.MoveElement(doc, vp.Id, DB.XYZ(shift_x, shift_y, 0.0))
                        doc.Regenerate()
                    move_viewport_label_to_top_left(vp)
                    curr_x += vp_w + gap_ft

                sheet_info = u", лист '{}'".format(s_num)

            t.Commit()
            report_ok.append(
                u"Пом. {}: создан план '{}' и {} развёрток{}.".format(
                    r_num, plan_name, len(created_elevs), sheet_info
                )
            )
        except Exception as ex:
            if t.HasStarted():
                t.RollBack()
            report_warn.append(u"Пом. {}: ошибка при создании — {}".format(r_num, str(ex)))

    output.print_md("## Результат генерации развёрток")
    if report_ok:
        output.print_md("### Успешно создано:")
        for line in report_ok:
            output.print_md("- " + line)
    if report_warn:
        output.print_md("### Предупреждения и пропуски:")
        for line in report_warn:
            output.print_md("- ⚠️ " + line)


if __name__ == "__main__":
    main()
