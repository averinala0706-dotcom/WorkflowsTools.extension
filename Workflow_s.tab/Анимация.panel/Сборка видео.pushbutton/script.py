# -*- coding: utf-8 -*-
__title__ = u"Сборка\nвидео"
__doc__ = u"Генерирует пошаговый анимационный ролик сборки интерьера или здания с текущего 3D-вида."

import codecs
import json
import os
import subprocess
import time

import clr
clr.AddReference("System")
clr.AddReference("PresentationCore")
clr.AddReference("PresentationFramework")
from System import Uri
from System.Collections.Generic import List
from System.Diagnostics import Process, ProcessStartInfo, ProcessWindowStyle
from System.Windows import Visibility
from System.Windows.Media.Imaging import BitmapCacheOption, BitmapImage

from Autodesk.Revit.DB import (
    BuiltInCategory,
    BuiltInParameter,
    CategoryType,
    Color,
    DisplayStyle,
    Element,
    ElementId,
    ElementOnPhaseStatus,
    ExportRange,
    FillPatternElement,
    FilteredElementCollector,
    ImageExportOptions,
    ImageFileType,
    ImageResolution,
    OverrideGraphicSettings,
    PhaseFilter,
    PhaseStatusPresentation,
    TransactionGroup,
    View3D,
    Wall,
    WallKind,
    ZoomFitType,
)
from pyrevit import forms, revit

doc = revit.doc
BUNDLE_DIR = os.path.dirname(__file__)
CONFIG_PATH = os.path.join(BUNDLE_DIR, "config.json")
BUILDER_PATH = os.path.join(BUNDLE_DIR, "video_builder.py")
XAML_PATH = os.path.join(BUNDLE_DIR, "ui.xaml")


def eid_val(eid):
    try:
        return eid.Value
    except AttributeError:
        return eid.IntegerValue


def load_config():
    with codecs.open(CONFIG_PATH, "r", "utf-8") as f:
        return json.load(f)


def find_python312():
    local_app = os.environ.get("LOCALAPPDATA", "")
    candidates = []
    if local_app:
        for ver in ("Python313", "Python312", "Python311", "Python310"):
            candidates.append(os.path.join(local_app, "Programs", "Python", ver, "python.exe"))
    for p in candidates:
        if os.path.exists(p):
            return p
    return "python"


def get_solid_fill(document):
    for fp in FilteredElementCollector(document).OfClass(FillPatternElement):
        if fp.GetFillPattern().IsSolidFill:
            return fp
    return None


def make_highlight(solid_fill, rgb, transp=0):
    ogs = OverrideGraphicSettings()
    col = Color(int(rgb[0]), int(rgb[1]), int(rgb[2]))
    if solid_fill is not None:
        ogs.SetSurfaceForegroundPatternId(solid_fill.Id)
        ogs.SetSurfaceForegroundPatternColor(col)
        ogs.SetSurfaceForegroundPatternVisible(True)
        ogs.SetCutForegroundPatternId(solid_fill.Id)
        ogs.SetCutForegroundPatternColor(col)
        ogs.SetCutForegroundPatternVisible(True)
    ogs.SetProjectionLineColor(col)
    if transp > 0:
        ogs.SetSurfaceTransparency(int(transp))
    return ogs


def make_ghost(solid_fill, transp=85):
    ogs = OverrideGraphicSettings()
    ogs.SetSurfaceTransparency(int(transp))
    ogs.SetHalftone(True)
    gray = Color(185, 185, 185)
    ogs.SetProjectionLineColor(gray)
    ogs.SetCutLineColor(gray)
    if solid_fill is not None:
        ogs.SetSurfaceForegroundPatternVisible(False)
        ogs.SetCutForegroundPatternVisible(False)
    return ogs


def capture_frame(document, frames_dir, target_name, pixel_size):
    before = set(f for f in os.listdir(frames_dir) if f.lower().endswith(".png"))
    prefix = os.path.splitext(target_name)[0]
    opts = ImageExportOptions()
    opts.ZoomType = ZoomFitType.FitToPage
    opts.PixelSize = int(pixel_size)
    opts.FilePath = os.path.join(frames_dir, prefix)
    opts.ExportRange = ExportRange.VisibleRegionOfCurrentView
    opts.HLRandWFViewsFileType = ImageFileType.PNG
    opts.ShadowViewsFileType = ImageFileType.PNG
    opts.ImageResolution = ImageResolution.DPI_150
    document.ExportImage(opts)

    after = set(f for f in os.listdir(frames_dir) if f.lower().endswith(".png"))
    created = list(after - before)
    dst_path = os.path.join(frames_dir, target_name)
    if created:
        src_path = os.path.join(frames_dir, created[0])
        if src_path != dst_path:
            if os.path.exists(dst_path):
                os.remove(dst_path)
            os.rename(src_path, dst_path)
    return dst_path


def safe_hide(document, view, ids):
    to_hide = List[ElementId]()
    for eid in ids:
        el = document.GetElement(eid)
        if el is not None and el.CanBeHidden(view) and not el.IsHidden(view):
            to_hide.Add(eid)
    if to_hide.Count > 0:
        view.HideElements(to_hide)


def safe_unhide(document, view, ids):
    to_unhide = List[ElementId]()
    for eid in ids:
        el = document.GetElement(eid)
        if el is not None and el.IsHidden(view):
            to_unhide.Add(eid)
    if to_unhide.Count > 0:
        view.UnhideElements(to_unhide)


def elem_sort_key(el):
    bb = el.get_BoundingBox(None)
    if bb is not None:
        return (round(bb.Min.X + bb.Min.Y, 2), eid_val(el.Id))
    return (0.0, eid_val(el.Id))


def elem_sort_z(el):
    bb = el.get_BoundingBox(None)
    if bb is not None:
        return (round(bb.Min.Z, 1), round(bb.Min.X + bb.Min.Y, 2), eid_val(el.Id))
    return (0.0, 0.0, eid_val(el.Id))


def cat_id_from_name(name):
    return getattr(BuiltInCategory, name, None)


def get_wall_type_name(el):
    try:
        wt = el.WallType
        if wt is None:
            return u""
        p = wt.get_Parameter(BuiltInParameter.SYMBOL_NAME_PARAM)
        if p is not None and p.AsString():
            return p.AsString()
        return Element.Name.__get__(wt)
    except Exception:
        return u""


def get_default_output_dir(cfg):
    if cfg.get("output_dir"):
        return cfg["output_dir"]
    doc_dir = os.path.dirname(doc.PathName) if doc.PathName else os.path.join(
        os.environ.get("USERPROFILE", ""), "Desktop"
    )
    return os.path.join(doc_dir, "StageAnimator_Output")


def find_phase_by_names(phases, names, fallback):
    lower_names = [n.lower() for n in names]
    for target in lower_names:
        for p in phases:
            if p.Name.strip().lower() == target:
                return p
    return fallback


def find_phase_filter(p_filters, names, pres_check=None, fallback=None):
    lower_names = [n.lower() for n in names]
    for target in lower_names:
        for f in p_filters:
            if f.Name.strip().lower() == target:
                return f
    if pres_check is not None:
        for f in p_filters:
            try:
                if pres_check(f):
                    return f
            except Exception:
                pass
    return fallback if fallback is not None else p_filters[0]


def run_export_and_build(view, cfg, options, preview_only=False):
    out_root = options.get("output_dir") or get_default_output_dir(cfg)
    if not os.path.exists(out_root):
        os.makedirs(out_root)
    safe_title = "".join(c for c in doc.Title if c.isalnum() or c in (" ", "_", "-")).strip() or "Model"
    ts = time.strftime("%Y%m%d_%H%M%S")
    sub_name = "_work_{}_{}".format(safe_title, "preview" if preview_only else ts)
    work_dir = os.path.join(out_root, sub_name)
    frames_dir = os.path.join(work_dir, "frames")
    if not os.path.exists(frames_dir):
        os.makedirs(frames_dir)
    if preview_only:
        for f in os.listdir(frames_dir):
            if f.lower().endswith(".png"):
                os.remove(os.path.join(frames_dir, f))

    phases = list(doc.Phases)
    view_phase_id = view.get_Parameter(BuiltInParameter.VIEW_PHASE).AsElementId()
    view_phase = doc.GetElement(view_phase_id) if eid_val(view_phase_id) != eid_val(ElementId.InvalidElementId) else phases[-1]

    def resolve_phase(opt_id_val, fallback):
        if opt_id_val is not None:
            for p in phases:
                if eid_val(p.Id) == opt_id_val:
                    return p
        return fallback

    ph_exist_def = find_phase_by_names(
        phases, [cfg["phases"]["existing"], u"Существующие", u"Existing", u"Обмер"], phases[0]
    )
    ph_new_def = find_phase_by_names(
        phases, [cfg["phases"]["new"], u"Монтаж", u"Новая конструкция", u"New Construction"],
        phases[1] if len(phases) >= 3 else view_phase
    )
    ph_finish_def = find_phase_by_names(
        phases, [u"Отделка", u"Чистовая", u"Finish"],
        phases[-1] if len(phases) >= 3 else ph_new_def
    )

    ph_exist = resolve_phase(options.get("phase_exist_id"), ph_exist_def)
    ph_new = resolve_phase(options.get("phase_new_id"), ph_new_def)
    ph_finish = resolve_phase(options.get("phase_finish_id"), ph_finish_def)

    p_filters = list(FilteredElementCollector(doc).OfClass(PhaseFilter))
    view_pf_id = view.get_Parameter(BuiltInParameter.VIEW_PHASE_FILTER).AsElementId()
    view_pf = doc.GetElement(view_pf_id) if eid_val(view_pf_id) != eid_val(ElementId.InvalidElementId) else p_filters[0]

    pf_all = find_phase_filter(
        p_filters,
        [cfg["phase_filters"]["all"], u"Показать все", u"Show All"],
        lambda f: (
            f.GetPhaseStatusPresentation(ElementOnPhaseStatus.Existing) == PhaseStatusPresentation.ShowByCategory
            and f.GetPhaseStatusPresentation(ElementOnPhaseStatus.New) == PhaseStatusPresentation.ShowByCategory
            and f.GetPhaseStatusPresentation(ElementOnPhaseStatus.Demolished) == PhaseStatusPresentation.ShowByCategory
        ),
        view_pf,
    )
    pf_prev_dem = find_phase_filter(
        p_filters,
        [cfg["phase_filters"]["prev_dem"], u"Показать предыдущую + снос", u"Show Previous + Demo"],
        lambda f: (
            f.GetPhaseStatusPresentation(ElementOnPhaseStatus.Existing) != PhaseStatusPresentation.DontShow
            and f.GetPhaseStatusPresentation(ElementOnPhaseStatus.Demolished) != PhaseStatusPresentation.DontShow
            and f.GetPhaseStatusPresentation(ElementOnPhaseStatus.New) == PhaseStatusPresentation.DontShow
        ),
        pf_all,
    )
    pf_prev_new = find_phase_filter(
        p_filters,
        [cfg["phase_filters"]["prev_new"], u"Показать предыдущую + новую", u"Show Previous + New", u"Показать полностью", u"Show Complete"],
        lambda f: (
            f.GetPhaseStatusPresentation(ElementOnPhaseStatus.Existing) != PhaseStatusPresentation.DontShow
            and f.GetPhaseStatusPresentation(ElementOnPhaseStatus.New) != PhaseStatusPresentation.DontShow
            and f.GetPhaseStatusPresentation(ElementOnPhaseStatus.Demolished) == PhaseStatusPresentation.DontShow
        ),
        view_pf,
    )

    solid_fill = get_solid_fill(doc)
    vcfg = cfg["video"]
    ogs_empty = OverrideGraphicSettings()
    ogs_red = make_highlight(solid_fill, vcfg.get("accent_red", [220, 38, 38]))
    ogs_orange = make_highlight(solid_fill, vcfg.get("accent_orange", [245, 130, 32]))
    ogs_blue = make_highlight(solid_fill, vcfg.get("accent_blue", [37, 99, 235]))
    ogs_green = make_highlight(solid_fill, vcfg.get("accent_green", [16, 163, 92]))
    ogs_ghost = make_ghost(solid_fill, vcfg.get("ghost_transparency", 85))
    ogs_wall_transp = OverrideGraphicSettings()
    ogs_wall_transp.SetSurfaceTransparency(int(vcfg.get("wall_transparency", 70)))
    ogs_floor_halftone = OverrideGraphicSettings()
    ogs_floor_halftone.SetHalftone(True)
    ogs_floor_halftone.SetSurfaceTransparency(60)
    if solid_fill is not None:
        gray_floor = Color(225, 225, 225)
        ogs_floor_halftone.SetSurfaceForegroundPatternId(solid_fill.Id)
        ogs_floor_halftone.SetSurfaceForegroundPatternColor(gray_floor)
        ogs_floor_halftone.SetSurfaceForegroundPatternVisible(True)

    doc_elems = [
        e for e in FilteredElementCollector(doc).WhereElementIsNotElementType()
        if e.Category is not None and e.Category.CategoryType == CategoryType.Model and e.CanBeHidden(view)
    ]

    finish_kw = cfg.get("keywords", {}).get("finish_walls", [])

    def is_finish_wall(el):
        if isinstance(el, Wall):
            wname = get_wall_type_name(el)
            return any(kw.lower() in wname.lower() for kw in finish_kw)
        return False

    ph_new_val = eid_val(ph_new.Id)
    ph_finish_val = eid_val(ph_finish.Id)
    active_new_vals = set([ph_new_val, ph_finish_val])
    dem_elems = [e.Id for e in doc_elems if eid_val(e.DemolishedPhaseId) in active_new_vals]

    new_walls_objs = [
        e for e in doc_elems
        if isinstance(e, Wall) and eid_val(e.CreatedPhaseId) == ph_new_val and not is_finish_wall(e)
    ]
    new_walls_objs.sort(key=elem_sort_key)
    new_walls = [e.Id for e in new_walls_objs]

    finish_walls = [
        e.Id for e in doc_elems
        if isinstance(e, Wall) and (
            (eid_val(e.CreatedPhaseId) in active_new_vals and is_finish_wall(e))
            or (ph_finish_val != ph_new_val and eid_val(e.CreatedPhaseId) == ph_finish_val)
        )
    ]

    def collect_by_cats(cat_names, phase_vals=None):
        if phase_vals is None:
            phase_vals = active_new_vals
        cat_vals = set()
        for cn in cat_names:
            bic = cat_id_from_name(cn)
            if bic is not None:
                cat_vals.add(int(bic))
        return [
            e.Id for e in doc_elems
            if eid_val(e.CreatedPhaseId) in phase_vals and eid_val(e.Category.Id) in cat_vals
        ]

    stage_map = {s["id"]: s for s in cfg["stages"]}
    doors_ids = collect_by_cats(stage_map.get("doors", {}).get("categories", []))
    finish_cat_ids = collect_by_cats(stage_map.get("finish", {}).get("categories", []))
    finish_wall_ids = list(finish_walls) if stage_map.get("finish", {}).get("include_finish_walls", True) else []
    finish_ids = finish_cat_ids + finish_wall_ids
    furniture_ids = collect_by_cats(stage_map.get("furniture", {}).get("categories", []))
    plumbing_ids = collect_by_cats(stage_map.get("plumbing", {}).get("categories", []))
    elec_fix_ids = collect_by_cats(stage_map.get("electric", {}).get("electrical_categories", ["OST_ElectricalFixtures"]))
    light_fix_ids = collect_by_cats(stage_map.get("electric", {}).get("lighting_categories", ["OST_LightingFixtures"]))
    final_decor_ids = collect_by_cats(stage_map.get("final", {}).get("categories", [
        "OST_Planting", "OST_Entourage", "OST_SpecialityEquipment",
        "OST_ElectricalEquipment", "OST_MechanicalEquipment",
        "OST_DataDevices", "OST_CommunicationDevices", "OST_AudioVisualDevices"
    ]))
    ceilings_ids = [
        e.Id for e in doc_elems
        if eid_val(e.Category.Id) == int(BuiltInCategory.OST_Ceilings)
    ]

    pixel_size = cfg["export"].get("preview_pixel_size", 800) if preview_only else cfg["export"].get("pixel_size", 1440)
    manifest_frames = []
    frame_counter = [0]
    enabled_map = options["enabled_stages"]

    def snap(tag, stage_idx, label, badge_color, duration):
        frame_counter[0] += 1
        fname = "{:03d}_{}.png".format(frame_counter[0], tag)
        fpath = capture_frame(doc, frames_dir, fname, pixel_size)
        manifest_frames.append({
            "path": fpath,
            "stage_index": stage_idx,
            "label": label,
            "badge_color": badge_color,
            "duration": duration,
        })

    preset = options.get("preset", "interior")
    total_stages = len(cfg["building_stages"]) if preset == "building" else len(cfg["stages"])

    tg = TransactionGroup(doc, "Stage Animator Export")
    tg.Start()
    try:
        if eid_val(view.ViewTemplateId) != eid_val(ElementId.InvalidElementId):
            with revit.Transaction("Detach Template"):
                view.ViewTemplateId = ElementId.InvalidElementId

        if options["hide_secbox"]:
            with revit.Transaction("Hide Helpers"):
                for bic in (BuiltInCategory.OST_SectionBox, BuiltInCategory.OST_Levels, BuiltInCategory.OST_Grids):
                    try:
                        cid = ElementId(bic)
                        if view.CanCategoryBeHidden(cid):
                            view.SetCategoryHidden(cid, True)
                    except Exception:
                        pass

        if preset == "building":
            b_stages = cfg["building_stages"]
            b_map = {s["id"]: s for s in b_stages}

            def collect_new_by_cats(cat_names):
                cat_vals = set()
                for cn in cat_names:
                    bic = cat_id_from_name(cn)
                    if bic is not None:
                        cat_vals.add(int(bic))
                return [
                    e.Id for e in doc_elems
                    if eid_val(e.CreatedPhaseId) == ph_new_val and eid_val(e.Category.Id) in cat_vals
                ]

            def is_curtain_wall(el):
                try:
                    return isinstance(el, Wall) and el.WallType is not None and el.WallType.Kind == WallKind.Curtain
                except Exception:
                    return False

            b_site_ids = collect_new_by_cats(b_map["b_site"]["categories"])
            b_frame_ids = collect_new_by_cats(b_map["b_frame"]["categories"])
            b_floors_ids = collect_new_by_cats(b_map["b_floors"]["categories"])

            b_walls_objs = [
                e for e in doc_elems
                if isinstance(e, Wall) and eid_val(e.CreatedPhaseId) == ph_new_val and not is_curtain_wall(e)
            ]
            b_walls_objs.sort(key=elem_sort_z)
            b_walls_ids = [e.Id for e in b_walls_objs]

            b_curtain_walls = [
                e.Id for e in doc_elems
                if eid_val(e.CreatedPhaseId) == ph_new_val and is_curtain_wall(e)
            ]
            b_glazing_ids = collect_new_by_cats(b_map["b_glazing"]["categories"]) + b_curtain_walls
            b_roof_ids = collect_new_by_cats(b_map["b_roof"]["categories"])

            # Прячем также прочую новую начинку, чтобы не висела в воздухе до финала
            known_vals = set(
                eid_val(x) for x in (b_site_ids + b_frame_ids + b_floors_ids + b_walls_ids + b_glazing_ids + b_roof_ids)
            )
            b_other_ids = [
                e.Id for e in doc_elems
                if eid_val(e.CreatedPhaseId) == ph_new_val and eid_val(e.Id) not in known_vals
            ]

            # 1. Существующее (Обмер)
            if enabled_map.get("b_obmer", True):
                st = b_map["b_obmer"]
                with revit.Transaction("BStage 1 Obmer"):
                    view.get_Parameter(BuiltInParameter.VIEW_PHASE).Set(ph_exist.Id)
                    view.get_Parameter(BuiltInParameter.VIEW_PHASE_FILTER).Set(pf_all.Id)
                snap("b_obmer", 1, st["label"], st["badge_color"], st["duration"])

            # 2. Демонтаж
            with revit.Transaction("BStage 2 Setup"):
                view.get_Parameter(BuiltInParameter.VIEW_PHASE).Set(ph_new.Id)
                if enabled_map.get("b_demontazh", True):
                    view.get_Parameter(BuiltInParameter.VIEW_PHASE_FILTER).Set(pf_prev_dem.Id)
                    for eid in dem_elems:
                        view.SetElementOverrides(eid, ogs_red)
            if enabled_map.get("b_demontazh", True):
                st = b_map["b_demontazh"]
                snap("b_demontazh_mark", 2, st["label"], st["badge_color"], st["duration_mark"])

            with revit.Transaction("BStage 2b Hide Future"):
                view.get_Parameter(BuiltInParameter.VIEW_PHASE_FILTER).Set(pf_prev_new.Id)
                all_to_hide = b_site_ids + b_frame_ids + b_floors_ids + b_walls_ids + b_glazing_ids + b_roof_ids + b_other_ids
                safe_hide(doc, view, all_to_hide)
            if enabled_map.get("b_demontazh", True):
                st = b_map["b_demontazh"]
                snap("b_demontazh_done", 2, st["label"], st["badge_color"], st["duration_done"])

            def run_b_stage(stage_key, stage_idx, ids, color_ogs):
                if not ids:
                    return
                if enabled_map.get(stage_key, True):
                    s = b_map[stage_key]
                    with revit.Transaction("BStage {} Mark".format(stage_idx)):
                        safe_unhide(doc, view, ids)
                        for eid in ids:
                            view.SetElementOverrides(eid, color_ogs)
                    snap("{}_mark".format(stage_key), stage_idx, s["label"], s["badge_color"], s["duration_mark"])

                    with revit.Transaction("BStage {} Done".format(stage_idx)):
                        for eid in ids:
                            view.SetElementOverrides(eid, ogs_empty)
                    snap("{}_done".format(stage_key), stage_idx, s["label"], s["badge_color"], s["duration_done"])
                else:
                    with revit.Transaction("BStage {} Unhide".format(stage_idx)):
                        safe_unhide(doc, view, ids)

            ogs_cyan = make_highlight(solid_fill, [14, 165, 233])
            ogs_orange_b = make_highlight(solid_fill, [245, 130, 32])
            ogs_slate = make_highlight(solid_fill, [71, 85, 105])

            run_b_stage("b_site", 3, b_site_ids, ogs_slate)
            run_b_stage("b_frame", 4, b_frame_ids, ogs_blue)
            run_b_stage("b_floors", 5, b_floors_ids, ogs_green)

            # 6. Стены снизу вверх
            if b_walls_ids:
                if enabled_map.get("b_walls", True):
                    st = b_map["b_walls"]
                    n_groups = max(1, int(st.get("groups", 3)))
                    if preview_only:
                        n_groups = 1
                    chunk = max(1, (len(b_walls_ids) + n_groups - 1) // n_groups)
                    prev_grp = []
                    for gi in range(n_groups):
                        grp = b_walls_ids[gi * chunk:(gi + 1) * chunk]
                        if not grp:
                            continue
                        with revit.Transaction("BStage 6 Walls {}".format(gi + 1)):
                            for eid in prev_grp:
                                view.SetElementOverrides(eid, ogs_empty)
                            safe_unhide(doc, view, grp)
                            for eid in grp:
                                view.SetElementOverrides(eid, ogs_blue)
                        snap("b_walls_p{}".format(gi + 1), 6, st["label"], st["badge_color"], st["duration_step"])
                        prev_grp = grp
                    with revit.Transaction("BStage 6 Walls Done"):
                        for eid in prev_grp:
                            view.SetElementOverrides(eid, ogs_empty)
                    snap("b_walls_done", 6, st["label"], st["badge_color"], st["duration_done"])
                else:
                    with revit.Transaction("BStage 6 Unhide"):
                        safe_unhide(doc, view, b_walls_ids)

            run_b_stage("b_glazing", 7, b_glazing_ids, ogs_cyan)
            run_b_stage("b_roof", 8, b_roof_ids, ogs_orange_b)

            if enabled_map.get("b_final", True):
                st = b_map["b_final"]
                with revit.Transaction("BStage 9 Final"):
                    safe_unhide(doc, view, b_other_ids)
                snap("b_final", 9, st["label"], st["badge_color"], st["duration"])

        else:
            # Режим "Интерьер"
            # Все существующие стены (не сносимые) для полупрозрачности на этапах 02–08
            dem_vals = set(eid_val(x) for x in dem_elems)
            all_walls_ids = [e.Id for e in doc_elems if isinstance(e, Wall)]
            exist_keep_walls = [
                e.Id for e in doc_elems
                if isinstance(e, Wall) and eid_val(e.CreatedPhaseId) != ph_new_val and eid_val(e.Id) not in dem_vals
            ]
            exist_keep_floors = [
                e.Id for e in doc_elems
                if eid_val(e.Category.Id) == int(BuiltInCategory.OST_Floors)
                and eid_val(e.CreatedPhaseId) != ph_new_val
                and eid_val(e.Id) not in dem_vals
            ]

            # 1. Обмер
            if enabled_map.get("obmer", True):
                st = stage_map["obmer"]
                with revit.Transaction("Stage 1 Obmer"):
                    view.get_Parameter(BuiltInParameter.VIEW_PHASE).Set(ph_exist.Id)
                    view.get_Parameter(BuiltInParameter.VIEW_PHASE_FILTER).Set(pf_all.Id)
                snap("obmer", 1, st["label"], st["badge_color"], st["duration"])

            # 2. Демонтаж
            with revit.Transaction("Stage 2 Setup"):
                view.get_Parameter(BuiltInParameter.VIEW_PHASE).Set(ph_new.Id)
                if enabled_map.get("demontazh", True):
                    view.get_Parameter(BuiltInParameter.VIEW_PHASE_FILTER).Set(pf_prev_dem.Id)
                    for eid in exist_keep_walls:
                        view.SetElementOverrides(eid, ogs_wall_transp)
                    for eid in exist_keep_floors:
                        view.SetElementOverrides(eid, ogs_floor_halftone)
                    for eid in dem_elems:
                        view.SetElementOverrides(eid, ogs_red)
            if enabled_map.get("demontazh", True):
                st = stage_map["demontazh"]
                snap("demontazh_mark", 2, st["label"], st["badge_color"], st["duration_mark"])

            with revit.Transaction("Stage 2b Hide Future"):
                view.get_Parameter(BuiltInParameter.VIEW_PHASE_FILTER).Set(pf_prev_new.Id)
                for eid in exist_keep_walls:
                    view.SetElementOverrides(eid, ogs_wall_transp)
                for eid in exist_keep_floors:
                    view.SetElementOverrides(eid, ogs_floor_halftone)
                all_future = (
                    new_walls + finish_ids + doors_ids + furniture_ids +
                    plumbing_ids + elec_fix_ids + light_fix_ids + final_decor_ids
                )
                if options["hide_ceilings"]:
                    all_future = all_future + ceilings_ids
                safe_hide(doc, view, all_future)
            if enabled_map.get("demontazh", True):
                st = stage_map["demontazh"]
                snap("demontazh_done", 2, st["label"], st["badge_color"], st["duration_done"])

            # 3. Монтаж стен
            if enabled_map.get("walls", True):
                st = stage_map["walls"]
                n_groups = max(1, int(st.get("groups", 3)))
                if preview_only:
                    n_groups = 1
                chunk = max(1, (len(new_walls) + n_groups - 1) // n_groups) if new_walls else 0
                prev_group = []
                for gi in range(n_groups):
                    grp = new_walls[gi * chunk:(gi + 1) * chunk] if chunk > 0 else []
                    if not grp:
                        continue
                    with revit.Transaction("Stage 3 Walls {}".format(gi + 1)):
                        for eid in prev_group:
                            view.SetElementOverrides(eid, ogs_wall_transp)
                        safe_unhide(doc, view, grp)
                        for eid in grp:
                            view.SetElementOverrides(eid, ogs_blue)
                    snap("walls_p{}".format(gi + 1), 3, st["label"], st["badge_color"], st["duration_step"])
                    prev_group = grp

                with revit.Transaction("Stage 3 Walls Done"):
                    for eid in prev_group:
                        view.SetElementOverrides(eid, ogs_wall_transp)
                snap("walls_done", 3, st["label"], st["badge_color"], st["duration_done"])
            else:
                with revit.Transaction("Stage 3 Unhide"):
                    safe_unhide(doc, view, new_walls)
                    for eid in new_walls:
                        view.SetElementOverrides(eid, ogs_wall_transp)

            def run_highlight_stage(stage_key, stage_idx, ids):
                if not ids:
                    return
                if enabled_map.get(stage_key, True):
                    s = stage_map[stage_key]
                    with revit.Transaction("Stage {} Mark".format(stage_idx)):
                        safe_unhide(doc, view, ids)
                        for eid in ids:
                            view.SetElementOverrides(eid, ogs_blue)
                    snap("{}_mark".format(stage_key), stage_idx, s["label"], s["badge_color"], s["duration_mark"])

                    with revit.Transaction("Stage {} Done".format(stage_idx)):
                        for eid in ids:
                            view.SetElementOverrides(eid, ogs_empty)
                    snap("{}_done".format(stage_key), stage_idx, s["label"], s["badge_color"], s["duration_done"])
                else:
                    with revit.Transaction("Stage {} Unhide".format(stage_idx)):
                        safe_unhide(doc, view, ids)

            run_highlight_stage("doors", 4, doors_ids)

            # 5. Отделка: полы — зелёным, отделка стен — синим
            if finish_ids:
                if enabled_map.get("finish", True):
                    st = stage_map["finish"]
                    with revit.Transaction("Stage 5 Mark"):
                        if ph_finish_val != ph_new_val:
                            view.get_Parameter(BuiltInParameter.VIEW_PHASE).Set(ph_finish.Id)
                            future_after_finish = furniture_ids + plumbing_ids + elec_fix_ids + light_fix_ids + final_decor_ids
                            if options["hide_ceilings"]:
                                future_after_finish = future_after_finish + ceilings_ids
                            safe_hide(doc, view, future_after_finish)
                        safe_unhide(doc, view, finish_ids)
                        for eid in finish_cat_ids:
                            view.SetElementOverrides(eid, ogs_green)
                        for eid in finish_wall_ids:
                            view.SetElementOverrides(eid, ogs_blue)
                    snap("finish_mark", 5, st["label"], st["badge_color"], st["duration_mark"])

                    with revit.Transaction("Stage 5 Done"):
                        for eid in finish_cat_ids:
                            view.SetElementOverrides(eid, ogs_empty)
                        for eid in finish_wall_ids:
                            view.SetElementOverrides(eid, ogs_wall_transp)
                    snap("finish_done", 5, st["label"], st["badge_color"], st["duration_done"])
                else:
                    with revit.Transaction("Stage 5 Unhide"):
                        if ph_finish_val != ph_new_val:
                            view.get_Parameter(BuiltInParameter.VIEW_PHASE).Set(ph_finish.Id)
                            future_after_finish = furniture_ids + plumbing_ids + elec_fix_ids + light_fix_ids + final_decor_ids
                            if options["hide_ceilings"]:
                                future_after_finish = future_after_finish + ceilings_ids
                            safe_hide(doc, view, future_after_finish)
                        safe_unhide(doc, view, finish_ids)
                        for eid in finish_wall_ids:
                            view.SetElementOverrides(eid, ogs_wall_transp)
            elif ph_finish_val != ph_new_val:
                with revit.Transaction("Stage 5 Phase"):
                    view.get_Parameter(BuiltInParameter.VIEW_PHASE).Set(ph_finish.Id)
                    future_after_finish = furniture_ids + plumbing_ids + elec_fix_ids + light_fix_ids + final_decor_ids
                    if options["hide_ceilings"]:
                        future_after_finish = future_after_finish + ceilings_ids
                    safe_hide(doc, view, future_after_finish)

            # Начиная с мебели гарантированно скрываем потолки, если выбрана опция
            if options["hide_ceilings"] and ceilings_ids:
                with revit.Transaction("Hide Ceilings"):
                    safe_hide(doc, view, ceilings_ids)

            run_highlight_stage("furniture", 6, furniture_ids)
            run_highlight_stage("plumbing", 7, plumbing_ids)

            # 8. Электрика (красный) + Освещение (оранжевый) на полупрозрачном каркасе
            if enabled_map.get("electric", True):
                st = stage_map["electric"]
                elec_vals = set(eid_val(x) for x in (elec_fix_ids + light_fix_ids))
                with revit.Transaction("Stage 8 Electric"):
                    vis_now = [
                        e.Id for e in FilteredElementCollector(doc, view.Id).WhereElementIsNotElementType()
                        if e.Category is not None and e.Category.CategoryType == CategoryType.Model
                    ]
                    for eid in vis_now:
                        if eid_val(eid) not in elec_vals:
                            view.SetElementOverrides(eid, ogs_ghost)
                    safe_unhide(doc, view, elec_fix_ids + light_fix_ids)
                    for eid in elec_fix_ids:
                        view.SetElementOverrides(eid, ogs_red)
                    for eid in light_fix_ids:
                        view.SetElementOverrides(eid, ogs_orange)
                snap("electric", 8, st["label"], st["badge_color"], st["duration"])
            else:
                with revit.Transaction("Stage 8 Unhide"):
                    safe_unhide(doc, view, elec_fix_ids + light_fix_ids)

            # 9. Готовый интерьер (в текущем стиле открытого 3D-вида)
            if enabled_map.get("final", True):
                st = stage_map["final"]
                with revit.Transaction("Stage 9 Final"):
                    safe_unhide(doc, view, final_decor_ids)
                    vis_all = [
                        e.Id for e in FilteredElementCollector(doc, view.Id).WhereElementIsNotElementType()
                        if e.Category is not None and e.Category.CategoryType == CategoryType.Model
                    ]
                    for eid in vis_all:
                        view.SetElementOverrides(eid, ogs_empty)
                snap("final", 9, st["label"], st["badge_color"], st["duration"])

    finally:
        tg.RollBack()

    aspect = options.get("aspect", "9:16")
    aspect_dims = {
        "9:16": (1080, 1920, "9x16"),
        "16:9": (1920, 1080, "16x9"),
        "1:1": (1080, 1080, "1x1"),
        "4:5": (1080, 1350, "4x5"),
    }
    vw, vh, aspect_tag = aspect_dims.get(aspect, (1080, 1920, "9x16"))
    video_cfg = dict(cfg["video"])
    video_cfg["width"] = vw
    video_cfg["height"] = vh

    out_mp4 = os.path.join(out_root, "{}_{}_{}.mp4".format(safe_title, ts, aspect_tag))
    manifest = {
        "title": options["title"],
        "subtitle": options["subtitle"],
        "total_stages": total_stages,
        "video": video_cfg,
        "output_mp4": out_mp4,
        "frames": manifest_frames,
    }
    manifest_path = os.path.join(work_dir, "manifest.json")
    with codecs.open(manifest_path, "w", "utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    py_exe = find_python312()
    args_str = '"{}" "{}"'.format(BUILDER_PATH, manifest_path)
    if preview_only:
        args_str += ' --preview-only'

    psi = ProcessStartInfo()
    psi.FileName = py_exe
    psi.Arguments = args_str
    psi.UseShellExecute = False
    psi.CreateNoWindow = True
    psi.WindowStyle = ProcessWindowStyle.Hidden
    psi.RedirectStandardOutput = True
    psi.RedirectStandardError = True

    proc = Process.Start(psi)
    stderr_str = proc.StandardError.ReadToEnd()
    proc.WaitForExit()
    if proc.ExitCode != 0:
        raise RuntimeError(stderr_str or "Unknown error")

    composed_dir = os.path.join(work_dir, "composed")
    return out_mp4, composed_dir, manifest_frames


def get_project_title_from_stamp(cfg, source_tag="PROJECT_ADDRESS"):
    if source_tag == "MANUAL":
        return cfg.get("title", u"ДИЗАЙН-ПРОЕКТ ИНТЕРЬЕРА")
    try:
        pi = doc.ProjectInformation
        if pi is not None:
            bip_map = {
                "PROJECT_ADDRESS": BuiltInParameter.PROJECT_ADDRESS,
                "PROJECT_NAME": BuiltInParameter.PROJECT_NAME,
                "PROJECT_BUILDING_NAME": BuiltInParameter.PROJECT_BUILDING_NAME,
            }
            if source_tag in bip_map:
                p = pi.get_Parameter(bip_map[source_tag])
                if p is not None:
                    val = p.AsString()
                    if val and val.strip():
                        return val.strip()
            else:
                p = pi.LookupParameter(source_tag)
                if p is not None:
                    val = p.AsString()
                    if val and val.strip():
                        return val.strip()
    except Exception:
        pass
    return cfg.get("title", u"ДИЗАЙН-ПРОЕКТ ИНТЕРЬЕРА")


class PhaseItem(object):
    def __init__(self, phase):
        self.Phase = phase
        self.IdVal = eid_val(phase.Id)
        self.Name = phase.Name


class FramePreviewItem(object):
    def __init__(self, title, img_path):
        self.Title = title
        self.ImgPath = img_path


class AnimatorWindow(forms.WPFWindow):
    def __init__(self, view, cfg):
        forms.WPFWindow.__init__(self, XAML_PATH)
        self.view = view
        self.cfg = cfg

        self.tb_title.Text = get_project_title_from_stamp(cfg, "PROJECT_ADDRESS")
        self.tb_subtitle.Text = cfg.get("subtitle", u"Пошаговая сборка")
        self.tb_output_dir.Text = get_default_output_dir(cfg)
        self.init_phases()

        self.cb_preset.SelectionChanged += self.on_preset_changed
        self.cb_title_source.SelectionChanged += self.on_title_source_changed
        self.btn_browse_out.Click += self.on_browse_out
        self.btn_preview.Click += self.on_preview
        self.btn_render.Click += self.on_render
        self.btn_config.Click += self.on_open_config
        self.lb_frames.SelectionChanged += self.on_frame_selected

    def init_phases(self):
        phases = list(doc.Phases)
        items_exist = [PhaseItem(p) for p in phases]
        items_new = [PhaseItem(p) for p in phases]
        items_fin = [PhaseItem(p) for p in phases]

        self.cb_phase_exist.ItemsSource = items_exist
        self.cb_phase_new.ItemsSource = items_new
        self.cb_phase_finish.ItemsSource = items_fin

        def pick_idx(items, names, default_idx):
            lower_names = [n.lower() for n in names]
            for target in lower_names:
                for i, it in enumerate(items):
                    if it.Name.strip().lower() == target:
                        return i
            return min(default_idx, len(items) - 1) if items else -1

        self.cb_phase_exist.SelectedIndex = pick_idx(
            items_exist, [self.cfg["phases"]["existing"], u"Существующие", u"Existing", u"Обмер"], 0
        )
        new_def = 1 if len(phases) >= 2 else 0
        self.cb_phase_new.SelectedIndex = pick_idx(
            items_new, [self.cfg["phases"]["new"], u"Монтаж", u"Новая конструкция", u"New Construction"], new_def
        )
        fin_def = len(phases) - 1
        self.cb_phase_finish.SelectedIndex = pick_idx(
            items_fin, [u"Отделка", u"Чистовая", u"Finish"], fin_def
        )

    def on_preset_changed(self, sender, args):
        if self.cb_preset.SelectedItem is None:
            return
        preset = str(self.cb_preset.SelectedItem.Tag)
        if preset == "building":
            self.panel_stages_interior.Visibility = Visibility.Collapsed
            self.panel_stages_building.Visibility = Visibility.Visible
            self.chk_hide_ceilings.Visibility = Visibility.Collapsed
            if self.tb_subtitle.Text.strip() == u"Пошаговая сборка":
                self.tb_subtitle.Text = u"Этапы строительства"
        else:
            self.panel_stages_interior.Visibility = Visibility.Visible
            self.panel_stages_building.Visibility = Visibility.Collapsed
            self.chk_hide_ceilings.Visibility = Visibility.Visible
            if self.tb_subtitle.Text.strip() == u"Этапы строительства":
                self.tb_subtitle.Text = u"Пошаговая сборка"

    def on_title_source_changed(self, sender, args):
        if self.cb_title_source.SelectedItem is None:
            return
        tag = str(self.cb_title_source.SelectedItem.Tag)
        self.tb_title.Text = get_project_title_from_stamp(self.cfg, tag)

    def on_browse_out(self, sender, args):
        try:
            picked = forms.pick_folder(title=u"Выбери папку для сохранения видео")
        except TypeError:
            picked = forms.pick_folder()
        if picked:
            self.tb_output_dir.Text = picked

    def collect_options(self):
        preset = "interior"
        if self.cb_preset.SelectedItem is not None:
            preset = str(self.cb_preset.SelectedItem.Tag)
        aspect = "9:16"
        if self.cb_aspect.SelectedItem is not None:
            aspect = str(self.cb_aspect.SelectedItem.Tag)
        return {
            "preset": preset,
            "aspect": aspect,
            "title": self.tb_title.Text.strip() or u"ДИЗАЙН-ПРОЕКТ ИНТЕРЬЕРА",
            "subtitle": self.tb_subtitle.Text.strip(),
            "output_dir": self.tb_output_dir.Text.strip(),
            "hide_ceilings": bool(self.chk_hide_ceilings.IsChecked),
            "hide_secbox": bool(self.chk_hide_secbox.IsChecked),
            "phase_exist_id": self.cb_phase_exist.SelectedItem.IdVal if self.cb_phase_exist.SelectedItem else None,
            "phase_new_id": self.cb_phase_new.SelectedItem.IdVal if self.cb_phase_new.SelectedItem else None,
            "phase_finish_id": self.cb_phase_finish.SelectedItem.IdVal if self.cb_phase_finish.SelectedItem else None,
            "enabled_stages": {
                "obmer": bool(self.chk_obmer.IsChecked),
                "demontazh": bool(self.chk_demontazh.IsChecked),
                "walls": bool(self.chk_walls.IsChecked),
                "doors": bool(self.chk_doors.IsChecked),
                "finish": bool(self.chk_finish.IsChecked),
                "furniture": bool(self.chk_furniture.IsChecked),
                "plumbing": bool(self.chk_plumbing.IsChecked),
                "electric": bool(self.chk_electric.IsChecked),
                "final": bool(self.chk_final.IsChecked),
                "b_obmer": bool(self.chk_b_obmer.IsChecked),
                "b_demontazh": bool(self.chk_b_demontazh.IsChecked),
                "b_site": bool(self.chk_b_site.IsChecked),
                "b_frame": bool(self.chk_b_frame.IsChecked),
                "b_floors": bool(self.chk_b_floors.IsChecked),
                "b_walls": bool(self.chk_b_walls.IsChecked),
                "b_glazing": bool(self.chk_b_glazing.IsChecked),
                "b_roof": bool(self.chk_b_roof.IsChecked),
                "b_final": bool(self.chk_b_final.IsChecked),
            },
        }

    def on_open_config(self, sender, args):
        subprocess.Popen(["notepad.exe", CONFIG_PATH])

    def on_frame_selected(self, sender, args):
        item = self.lb_frames.SelectedItem
        if item is None or not os.path.exists(item.ImgPath):
            return
        bmp = BitmapImage()
        bmp.BeginInit()
        bmp.UriSource = Uri(item.ImgPath)
        bmp.CacheOption = BitmapCacheOption.OnLoad
        bmp.EndInit()
        self.img_preview.Source = bmp
        self.img_preview.Visibility = Visibility.Visible
        self.tb_preview_hint.Visibility = Visibility.Collapsed

    def on_preview(self, sender, args):
        self.tb_status.Text = u"Выгружаю кадры предпросмотра..."
        try:
            opts = self.collect_options()
            _, composed_dir, frames = run_export_and_build(self.view, self.cfg, opts, preview_only=True)
            items = []
            for idx, fr in enumerate(frames):
                cpath = os.path.join(composed_dir, "comp_{:03d}.png".format(idx + 1))
                items.append(FramePreviewItem(u"{}. {}".format(idx + 1, fr["label"]), cpath))
            self.lb_frames.ItemsSource = items
            if items:
                self.lb_frames.SelectedIndex = 0
            self.tb_status.Text = u"Предпросмотр готов ({} кадров). Выбери кадр справа.".format(len(items))
        except Exception as ex:
            self.tb_status.Text = u"Ошибка: {}".format(ex)

    def on_render(self, sender, args):
        self.tb_status.Text = u"Идёт выгрузка и сборка MP4..."
        try:
            opts = self.collect_options()
            out_mp4, _, frames = run_export_and_build(self.view, self.cfg, opts, preview_only=False)
            self.tb_status.Text = u"Готово! Сохранено: {}".format(out_mp4)
            subprocess.Popen(["explorer", "/select,", out_mp4])
        except Exception as ex:
            self.tb_status.Text = u"Ошибка: {}".format(ex)


def main():
    view = doc.ActiveView
    if not isinstance(view, View3D) or view.IsTemplate:
        forms.alert(
            u"Открой 3D-вид с настроенным ракурсом и 3D-разрезом, затем запусти кнопку снова.",
            title=u"Нужен 3D-вид",
        )
        return

    cfg = load_config()
    win = AnimatorWindow(view, cfg)
    win.ShowDialog()


if __name__ == "__main__":
    main()
