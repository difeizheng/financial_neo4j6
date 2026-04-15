"""
pages/3_modify_params.py — Parameter modification page with trial run support.

Allows users to edit parameter values from 参数输入表,
recalculate the model via the formulas engine, and persist changes to Neo4j.

Features:
- Trial run history: each "Save & Recalculate" creates a trial record
- Trial management: load, rename, delete, compare multiple trials
- Categories ordered by Excel row number
- Indicators ordered by row within each category
- Tree-indented parent/child hierarchy
- Input type auto-detection: date / percent (slider) / text (read-only) / number
- Per-indicator hide/show toggle, persisted to hidden_indicators.json
"""
from __future__ import annotations

import logging
import sys
import json
import threading
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import streamlit as st

import config
import src.graph.impact_analyzer
from src.task.manager import TaskManager
from src.task.trial_store import TrialStore

logger = logging.getLogger(__name__)

st.set_page_config(page_title="修改参数值", page_icon="✏️", layout="wide")


# ── TrialStore (init early) ─────────────────────────────────────────────────────

def get_trial_store() -> TrialStore:
    if "trial_store" not in st.session_state:
        db_path = config.TASKS_DIR / "trial_runs.db"
        st.session_state.trial_store = TrialStore(db_path)
    return st.session_state.trial_store


ts = get_trial_store()


# ── TaskManager (init early so the task selector can use it) ───────────────────

def get_task_manager() -> TaskManager:
    if "task_manager" not in st.session_state:
        st.session_state.task_manager = TaskManager(config.TASKS_DIR)
    return st.session_state.task_manager


tm = get_task_manager()
task_id = st.session_state.get("current_task_id")

# ── 初始化默认状态（只在 key 不存在时设置，绝不修改已存在的值）──────────────
if task_id:
    defaults = {
        "param_changes": {},
        "impact_preview": None,
        "impact_diff": None,
        "impact_graph_html": None,
        "_recalc_running": False,
        "_recalc_thread": None,
    }
    for key, val in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = val

# ── Load data (only when a task is selected) ─────────────────────────────────────

@st.cache_data
def load_indicators(task_id: str):
    path = tm.get_indicators_path(task_id)
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


@st.cache_data
def load_sheet_configs(task_id: str):
    path = tm.get_config_path(task_id)
    if not path.exists():
        return {}
    cfg = json.loads(path.read_text(encoding="utf-8"))
    return cfg.get("sheet_configs", {})


# ── Helper functions（移到顶层，确保随时可用）─────────────────────────────────
def is_editable(ind: dict) -> bool:
    fr = ind.get("formula_raw") or ""
    return bool(ind.get("is_input")) and not str(fr).startswith("=")


def group_by_category(params):
    groups: dict[str, list] = {}
    for p in params:
        cat = p.get("category") or p.get("sheet_category") or "未分类"
        groups.setdefault(cat, []).append(p)
    return groups


# ── 辅助函数（全部在顶层定义，接受 task_id 参数）──────────────────────────────
def _load_hidden(task_id: str) -> set:
    path = tm.get_hidden_indicators_path(task_id)
    if path.exists():
        try:
            return set(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            return set()
    return set()


def _save_hidden(task_id: str, hidden: set):
    path = tm.get_hidden_indicators_path(task_id)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(list(hidden), ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _toggle_hidden(task_id: str, ind_id: str):
    hidden = _load_hidden(task_id)
    if ind_id in hidden:
        hidden.discard(ind_id)
    else:
        hidden.add(ind_id)
    _save_hidden(task_id, hidden)
    st.rerun()


def _toggle_hidden_current(ind_id: str):
    tid = st.session_state.get("current_task_id")
    if tid:
        _toggle_hidden(tid, ind_id)


def _load_hidden_current() -> set:
    tid = st.session_state.get("current_task_id")
    return _load_hidden(tid) if tid else set()


def _get_original_values() -> dict:
    """从 indicators.json 获取原始值（用于恢复原始值）"""
    result = {}
    for ind in indicators:
        vals = ind.get("values_json") or []
        if isinstance(vals, str):
            try:
                vals = json.loads(vals)
            except Exception:
                vals = []
        result[ind["id"]] = vals if vals else [ind.get("value_year1")]
    return result


def _ensure_snapshot_saved() -> dict:
    """确保原始值快照已保存到数据库，返回快照字典"""
    if not task_id:
        return {}
    snapshot = ts.get_snapshot(task_id)
    if snapshot:
        return snapshot
    snapshot = _get_original_values()
    ts.save_snapshot(task_id, snapshot)
    return snapshot


def _has_snapshot_saved() -> bool:
    """检查是否已保存原始值快照"""
    return ts.has_snapshot(task_id) if task_id else False


def _load_current_trial_params() -> dict:
    """从最新试算记录加载参数修改"""
    if not task_id:
        return {}
    trials = ts.get_trials(task_id)
    if not trials:
        return {}
    latest_trial = trials[0]
    params = ts.get_params(latest_trial["id"])
    result = {}
    for p in params:
        new_vals = p.get("new_values", [])
        result[p["indicator_id"]] = new_vals
    return result


def _has_trial_records() -> bool:
    """检查是否有试算记录"""
    return ts.trial_count(task_id) > 0


if task_id:
    meta = tm.get_task(task_id)
    if not meta:
        st.error("任务不存在。")
        st.stop()

    # Require Step 3 to be done
    if meta.step3.status != "done":
        st.error("请先完成 Step 3（加载到Neo4j）后再修改参数。")
        if st.button("返回任务详情"):
            st.switch_page("pages/2_task_detail.py")
        st.stop()

    indicators = load_indicators(task_id)
    sheet_configs = load_sheet_configs(task_id)

    editable_params = [ind for ind in indicators if is_editable(ind)]

    # Sort by Excel row number
    editable_params.sort(key=lambda ind: ind.get("row") or 0)

    groups = group_by_category(editable_params)

    # Sort categories by the minimum row number of their indicators (Excel order)
    categories = sorted(
        groups.keys(),
        key=lambda cat: min(p.get("row", 0) for p in groups[cat]),
    )

    # ── 重算完成检测 ──────────────────
    # 注意：不在这里修改任何 session_state（避免触发状态变更循环）
    _recalc_in_progress = st.session_state.get("_recalc_running", False)
    
    # 显示成功消息（只读取，不修改）
    if st.session_state.get("_recalc_success"):
        count = st.session_state.get("_recalc_count", 0)
        st.cache_data.clear()
        st.success(f"✅ 重算完成，已更新 {count} 个指标的值！")
    # 显示失败消息（只读取，不修改）
    elif st.session_state.get("_recalc_error"):
        err = st.session_state.get("_recalc_error", "")
        st.error(f"❌ 重算失败: {err}")
    # 显示进行中消息
    elif _recalc_in_progress:
        msgs = st.session_state.get("_recalc_msgs", [])
        msg = msgs[-1] if msgs else "正在重算..."
        if "加载 Excel" in msg or not msgs:
            st.info(f"⏳ {msg}（首次加载 Excel 模型约需 1 分钟，后续重算将复用缓存约 10 秒）")
        else:
            st.info(f"⏳ {msg}")

    hidden_set = _load_hidden_current()


# ── Value helpers ──────────────────────────────────────────────────────────────

def _to_float(val) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        try:
            return float(val)
        except (ValueError, TypeError):
            return None
    return None


def get_current_value(ind: dict):
    """Get the current (possibly overridden) value for an indicator."""
    ind_id = ind["id"]
    
    # 优先从 param_changes 获取（用户修改的输入参数值）
    param_changes = st.session_state.get("param_changes", {})
    if ind_id in param_changes:
        return param_changes[ind_id]
    
    # 然后从重算结果获取（非输入参数的计算值）
    new_values = st.session_state.get("_recalc_new_values", {})
    if ind_id in new_values:
        vals = new_values[ind_id]
        if isinstance(vals, list) and vals:
            return vals[0]
        return vals
    
    # 最后从原始指标获取
    vals_raw = ind.get("values_json") or []
    if isinstance(vals_raw, str):
        try:
            vals_raw = json.loads(vals_raw)
        except Exception:
            vals_raw = []
    if isinstance(vals_raw, list) and vals_raw:
        return vals_raw[0]
    return ind.get("value_year1")


def get_all_years(ind: dict) -> list:
    ind_id = ind["id"]
    
    # 输入参数从 param_changes 获取
    param_changes = st.session_state.get("param_changes", {})
    if ind_id in param_changes:
        val = param_changes[ind_id]
        return [val] if not isinstance(val, list) else val
    
    # 计算指标从重算结果获取
    new_values = st.session_state.get("_recalc_new_values", {})
    if ind_id in new_values:
        vals = new_values[ind_id]
        if isinstance(vals, list) and len(vals) == 48:
            return [_to_float(v) if v is not None else None for v in vals]
        if isinstance(vals, list) and vals:
            return vals
    
    # 从原始指标获取
    vals_raw = ind.get("values_json") or []
    if isinstance(vals_raw, str):
        try:
            vals_raw = json.loads(vals_raw)
        except Exception:
            vals_raw = []
    if isinstance(vals_raw, list) and len(vals_raw) == 48:
        return [_to_float(v) if v is not None else None for v in vals_raw]
    first = _to_float(ind.get("value_year1"))
    return [first if first is not None else 0.0]


# ── Input type detection ───────────────────────────────────────────────────────

def _detect_input_type(ind: dict) -> str:
    """Return: 'date' | 'percent' | 'text' | 'number'"""
    formula = str(ind.get("formula_raw") or "")
    unit = ind.get("unit") or ""
    value = ind.get("value_year1")

    # Date: formula_raw contains datetime string
    if "00:00:00" in formula:
        return "date"
    # Percent: unit is %
    if unit == "%":
        return "percent"
    # Text: value is a non-numeric string
    if value is not None and isinstance(value, str) and _to_float(value) is None:
        return "text"
    return "number"


def _parse_date_value(val) -> date | None:
    """Parse a date value from various formats."""
    if val is None:
        return None
    if isinstance(val, date):
        return val
    s = str(val)
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


# ── UI render helpers ──────────────────────────────────────────────────────────

def _render_indicator_row(ind: dict, depth: int = 0, hidden_set: set = None):
    """Render a single indicator with appropriate input widget and hide toggle."""
    if hidden_set is None:
        hidden_set = set()
    
    # 确保 param_changes 已初始化
    if "param_changes" not in st.session_state:
        st.session_state.param_changes = {}

    ind_id = ind["id"]
    name = ind.get("name", ind_id)
    unit = ind.get("unit") or ""
    seq = ind.get("section_number") or str(ind.get("row") or "")
    input_type = _detect_input_type(ind)
    current = get_current_value(ind)

    # Indent columns: [indent, seq, name, input, unit, hide_btn]
    # depth=0: no indent col; depth=1: 1 indent col
    if depth == 0:
        col_seq, col_name, col_input, col_unit, col_btn = st.columns([1, 3, 2, 1, 1])
    else:
        col_indent, col_seq, col_name, col_input, col_unit, col_btn = st.columns([0.5, 1, 3, 2, 1, 1])
        with col_indent:
            st.markdown("&nbsp;", unsafe_allow_html=True)

    with col_seq:
        st.caption(seq)

    with col_name:
        if depth > 0:
            st.markdown(f"↳ {name}")
        else:
            st.markdown(f"**{name}**")

    with col_input:
        if input_type == "date":
            parsed = _parse_date_value(current)
            default_date = parsed if parsed else date(2023, 1, 1)
            new_val = st.date_input(
                "日期",
                value=default_date,
                key=f"val_{ind_id}",
                label_visibility="collapsed",
            )
            # Store as ISO string for consistency
            new_val_store = new_val.strftime("%Y-%m-%d") if new_val else None

        elif input_type == "percent":
            float_val = _to_float(current) or 0.0
            # Clamp to [0, 1]
            float_val = max(0.0, min(1.0, float_val))
            pct_display = round(float_val * 100, 4)
            new_pct = st.slider(
                "%",
                min_value=0.0,
                max_value=100.0,
                value=pct_display,
                step=0.1,
                format="%.1f%%",
                key=f"val_{ind_id}",
                label_visibility="collapsed",
            )
            new_val = new_pct / 100.0
            new_val_store = new_val

        elif input_type == "text":
            st.caption(str(current) if current is not None else "—")
            new_val_store = None  # read-only, no change

        else:  # number
            float_val = _to_float(current)
            new_val = st.number_input(
                "值",
                value=float(float_val) if float_val is not None else 0.0,
                format="%.6g",
                key=f"val_{ind_id}",
                label_visibility="collapsed",
            )
            new_val_store = new_val

    with col_unit:
        st.caption(unit or "—")

    with col_btn:
        # Hide button (only for non-text types)
        if st.button("🙈", key=f"hide_{ind_id}", help="隐藏此指标"):
            _toggle_hidden_current(ind_id)

        # Apply button (only for editable types)
        if input_type != "text" and new_val_store is not None:
            if st.button("✓", key=f"apply_{ind_id}", help="应用修改"):
                st.session_state.param_changes[ind_id] = new_val_store

                # 查询影响预览
                try:
                    from src.graph.impact_analyzer import ImpactAnalyzer
                    logger.info(f"[预览] task_id={task_id}, ind_id={ind_id}")
                    with ImpactAnalyzer(
                        config.NEO4J_URI,
                        config.NEO4J_USER,
                        config.NEO4J_PASSWORD,
                        task_id=task_id
                    ) as analyzer:
                        downstream = analyzer.get_downstream(ind_id, max_depth=8)
                        logger.info(f"[预览] downstream count={len(downstream)}")
                        # 直接从 downstream 计算 stats，避免重复查询
                        if downstream:
                            max_depth_val = max(d["depth"] for d in downstream)
                            sheets = sorted(set(d.get("sheet", "") for d in downstream if d.get("sheet")))
                            stats = {
                                "count": len(downstream),
                                "max_depth": max_depth_val,
                                "sheets": sheets,
                            }
                        else:
                            stats = {"count": 0, "max_depth": 0, "sheets": []}
                    st.session_state.impact_preview = {
                        "ind_id": ind_id,
                        "changed_name": name,
                        "nodes": downstream,
                        "stats": stats,
                    }
                except Exception as e:
                    logger.warning(f"影响预览查询失败: task_id={task_id}, ind_id={ind_id}, error={e}")
                    st.session_state.impact_preview = {
                        "ind_id": ind_id,
                        "changed_name": name,
                        "nodes": [],
                        "stats": {},
                        "error": str(e),
                    }

                st.rerun()

    st.divider()


def _render_hidden_row(ind: dict):
    """Render a collapsed/hidden indicator row with a show button."""
    ind_id = ind["id"]
    name = ind.get("name", ind_id)
    unit = ind.get("unit") or ""
    seq = ind.get("section_number") or str(ind.get("row") or "")

    col_seq, col_name, col_unit, col_btn = st.columns([1, 5, 1, 1])
    with col_seq:
        st.caption(seq)
    with col_name:
        st.markdown(f"<span style='color:gray'>~~{name}~~</span>", unsafe_allow_html=True)
    with col_unit:
        st.caption(unit or "—")
    with col_btn:
        if st.button("👁", key=f"show_{ind_id}", help="显示此指标"):
            _toggle_hidden_current(ind_id)


def _render_category(params: list, hidden_set: set):
    """Render all indicators in a category with tree-indented parent/child hierarchy."""
    # Separate roots and children
    roots = [p for p in params if not p.get("parent_id")]
    children_map: dict[str, list] = {}
    for p in params:
        pid = p.get("parent_id")
        if pid:
            children_map.setdefault(pid, []).append(p)

    for root in roots:
        root_id = root["id"]
        if root_id in hidden_set:
            _render_hidden_row(root)
        else:
            _render_indicator_row(root, depth=0, hidden_set=hidden_set)

        # Render children (indented), regardless of root visibility
        for child in children_map.get(root_id, []):
            child_id = child["id"]
            if child_id in hidden_set:
                # Show hidden child with indent (不使用嵌套列，改用文本缩进)
                name = child.get("name", child_id)
                unit = child.get("unit") or ""
                seq = child.get("section_number") or str(child.get("row") or "")
                st.markdown(f"&nbsp;&nbsp;&nbsp;&nbsp;👁 {seq} ~~{name}~~ ({unit or '—'})")
                if st.button("显示", key=f"show_child_{child_id}"):
                    _toggle_hidden_current(child_id)
            else:
                _render_indicator_row(child, depth=1, hidden_set=hidden_set)

    # Render any orphan children (parent not in this category's roots)
    root_ids = {r["id"] for r in roots}
    for p in params:
        pid = p.get("parent_id")
        if pid and pid not in root_ids:
            if p["id"] in hidden_set:
                _render_hidden_row(p)
            else:
                _render_indicator_row(p, depth=0, hidden_set=hidden_set)


# ── Action functions ────────────────────────────────────────────────────────────

def _do_save_and_recalculate():
    """Run recalculation synchronously (avoid Neo4j threading issues), update Neo4j on completion."""
    changes = st.session_state.get("param_changes", {})
    if not changes:
        return

    st.session_state["_recalc_success"] = False
    st.session_state["_recalc_error"] = ""
    st.session_state["_recalc_count"] = 0
    st.session_state["_recalc_msgs"] = []
    st.session_state["_recalc_running"] = True

    snapshot_dict = _ensure_snapshot_saved()
    st.session_state["_snapshot_before"] = snapshot_dict
    st.session_state.param_changes = {}

    model_cache = st.session_state.get("_excel_model_cache", {})

    progress_msgs = []
    def report(msg: str):
        progress_msgs.append(msg)
        st.session_state["_recalc_msgs"] = progress_msgs

    computed_diff = []
    try:
        with st.spinner("正在重算模型，请稍候..."):
            from src.graph.recalculator import ParameterRecalculator

            recalc = ParameterRecalculator(
                task_id=task_id,
                excel_path=tm.get_excel_path(task_id),
                indicators=indicators,
                sheet_configs=sheet_configs,
                model_cache=model_cache,
            )

            report("加载 Excel 计算模型...")
            new_values = recalc.recalculate(
                changes=changes,
                progress_callback=report,
            )

            report("更新 Neo4j...")
            from src.graph.loader import GraphLoader
            with GraphLoader(
                config.NEO4J_URI,
                config.NEO4J_USER,
                config.NEO4J_PASSWORD,
                task_id=task_id,
            ) as loader:
                loader.update_indicator_values(new_values)

            computed_diff = _compute_diff(snapshot_dict, new_values)
            st.session_state.impact_diff = computed_diff
            st.session_state["_recalc_new_values"] = new_values
            st.session_state["_recalc_old_snapshot"] = snapshot_dict

            preview = st.session_state.get("impact_preview")
            if preview:
                changed_ind = next((i for i in indicators if i["id"] == preview["ind_id"]), None)
                if changed_ind:
                    try:
                        html = _build_impact_graph(changed_ind, preview["nodes"], new_values, snapshot_dict)
                        st.session_state.impact_graph_html = html
                    except Exception as e:
                        logger.warning(f"影响图渲染失败: {e}")
                        st.session_state.impact_graph_html = None

            st.session_state["_recalc_success"] = True
            st.session_state["_recalc_count"] = len(new_values)
            st.session_state["_recalc_msgs"] = progress_msgs
            st.session_state["_recalc_running"] = False

            st.success(f"✅ 重算完成，已更新 {len(new_values)} 个指标的值！")
            st.cache_data.clear()

            _save_trial_record(changes, new_values, snapshot_dict, computed_diff)

    except Exception as e:
        logger.exception(f"重算失败: {e}")
        st.session_state["_recalc_error"] = str(e)
        st.session_state["_recalc_running"] = False
        st.error(f"❌ 重算失败: {e}")


def _save_trial_record(changes: dict, new_values: dict, old_snapshot: dict, diffs: list[dict]):
    """创建并保存试算记录"""
    trial_id = ts.create_trial(task_id)

    params_list = []
    for ind_id, new_val in changes.items():
        old_vals = old_snapshot.get(ind_id, [])
        params_list.append({
            "indicator_id": ind_id,
            "old_values": old_vals,
            "new_values": [new_val],
        })
    ts.save_params(trial_id, params_list)

    ts.save_results(trial_id, new_values)

    diffs_for_db = []
    for d in diffs:
        diffs_for_db.append({
            "indicator_id": d.get("id") or d.get("indicator_id"),
            "sheet": d.get("sheet", ""),
            "row": d.get("row", 0),
            "old_val": d.get("old_val"),
            "new_val": d.get("new_val"),
            "delta": d.get("delta"),
            "delta_pct": d.get("delta_pct"),
            "depth": d.get("depth", -1),
        })
    ts.save_diffs(trial_id, diffs_for_db)

    st.session_state["loaded_trial_id"] = trial_id
    st.toast(f"试算记录已保存：{ts.get_trial(trial_id)['name']}")


def _compute_diff(old_snapshot: dict, new_values: dict) -> list[dict]:
    """
    对比快照与重算后的新值，返回变化的指标列表。
    包含：指标名称、sheet、Excel行号、旧值、新值、变化量、变化率、依赖深度、是否输入参数。
    """
    preview = st.session_state.get("impact_preview", {})
    downstream_nodes = preview.get("nodes", [])
    depth_map = {n["id"]: n.get("depth", 0) for n in downstream_nodes}
    
    changed_ind_id = preview.get("ind_id")
    if changed_ind_id:
        depth_map[changed_ind_id] = 0
    
    def is_numeric(v):
        if v is None:
            return False
        if isinstance(v, (int, float)):
            return True
        if isinstance(v, str):
            try:
                float(v)
                return True
            except (ValueError, TypeError):
                return False
        return False
    
    def to_float(v):
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return float(v)
        if isinstance(v, str):
            try:
                return float(v)
            except (ValueError, TypeError):
                return None
        return None
    
    diffs = []
    for ind in indicators:
        ind_id = ind["id"]
        old_vals = old_snapshot.get(ind_id, [])
        new_vals = new_values.get(ind_id, [])

        old_first = old_vals[0] if old_vals else None
        new_first = new_vals[0] if new_vals else None

        if old_first is None and new_first is None:
            continue

        delta = None
        delta_pct = None
        
        old_num = to_float(old_first)
        new_num = to_float(new_first)
        
        if old_num is not None and new_num is not None:
            if old_num != 0:
                delta = new_num - old_num
                delta_pct = delta / abs(old_num) * 100
            else:
                delta = new_num - old_num

        if old_first != new_first:
            ind_full_id = f"{task_id}__{ind_id}" if task_id else ind_id
            depth = depth_map.get(ind_full_id, depth_map.get(ind_id, -1))
            
            diffs.append({
                "id": ind_id,
                "name": ind.get("name", ind_id),
                "sheet": ind.get("sheet", ""),
                "row": ind.get("row", 0),
                "unit": ind.get("unit", ""),
                "old_val": old_num if is_numeric(old_first) else old_first,
                "new_val": new_num if is_numeric(new_first) else new_first,
                "delta": delta,
                "delta_pct": delta_pct,
                "depth": depth,
                "is_input": ind.get("is_input", False),
                "formula_raw": ind.get("formula_raw", ""),
            })

    diffs.sort(key=lambda d: abs(d.get("delta_pct") or (d.get("delta") or 0)), reverse=True)
    return diffs


def _render_diff_table():
    """显示差异对比表（重算完成后），支持排序、分组、筛选"""
    diffs = st.session_state.get("impact_diff")
    if not diffs:
        return

    st.markdown("### 📊 指标变化对比")

    increased = sum(1 for d in diffs if (d.get("delta") or 0) > 0)
    decreased = sum(1 for d in diffs if (d.get("delta") or 0) < 0)
    cols_stat = st.columns(4)
    with cols_stat[0]:
        st.metric("变化总数", len(diffs))
    with cols_stat[1]:
        st.metric("↑ 增加", increased, delta_color="normal")
    with cols_stat[2]:
        st.metric("↓ 减少", decreased, delta_color="inverse")
    with cols_stat[3]:
        input_cnt = sum(1 for d in diffs if d.get("is_input"))
        st.metric("输入参数", input_cnt)

    st.divider()

    col_sort, col_group, col_filter_sheet, col_filter_depth = st.columns([1, 1, 1.5, 1])
    
    with col_sort:
        sort_mode = st.selectbox(
            "排序方式",
            options=["变化率降序", "Excel位置排序"],
            key="diff_sort_mode",
            label_visibility="collapsed",
        )
    
    with col_group:
        group_mode = st.selectbox(
            "分组方式",
            options=["不分组", "按sheet分组", "按深度分组"],
            key="diff_group_mode",
            label_visibility="collapsed",
        )
    
    sheets = sorted(set(d.get("sheet", "") for d in diffs))
    with col_filter_sheet:
        filter_sheet = st.multiselect(
            "筛选sheet",
            options=sheets,
            default=sheets,
            key="diff_filter_sheet",
            label_visibility="collapsed",
        )
    
    depths = sorted(set(d.get("depth", -1) for d in diffs))
    depth_labels = ["修改参数" if d == 0 else f"第{d}层" if d > 0 else "未知深度" for d in depths]
    with col_filter_depth:
        filter_depth = st.multiselect(
            "筛选深度",
            options=depths,
            default=depths,
            format_func=lambda d: "修改参数" if d == 0 else f"第{d}层" if d > 0 else "未知深度",
            key="diff_filter_depth",
            label_visibility="collapsed",
        )

    filtered_diffs = [d for d in diffs if d.get("sheet", "") in filter_sheet and d.get("depth", -1) in filter_depth]
    
    if sort_mode == "Excel位置排序":
        filtered_diffs.sort(key=lambda d: (d.get("sheet", ""), d.get("row", 0)))
    else:
        filtered_diffs.sort(key=lambda d: abs(d.get("delta_pct") or (d.get("delta") or 0)), reverse=True)

    st.caption(f"当前显示 {len(filtered_diffs)} 个指标")

    def fmt(v):
        if v is None:
            return "—"
        if isinstance(v, float):
            return f"{v:.6g}"
        return str(v)

    def pct_fmt(p):
        if p is None:
            return "—"
        return f"{p:+.2f}%"

    def depth_fmt(d):
        if d is None or d < 0:
            return "—"
        if d == 0:
            return "参数"
        return f"L{d}"

    if group_mode == "按sheet分组":
        sheet_groups = {}
        for d in filtered_diffs:
            sheet = d.get("sheet", "未知")
            sheet_groups.setdefault(sheet, []).append(d)
        
        for sheet in sorted(sheet_groups.keys()):
            items = sheet_groups[sheet]
            with st.expander(f"📄 {sheet} ({len(items)}个)", expanded=True):
                rows = []
                for d in items:
                    rows.append({
                        "指标": d["name"],
                        "行号": d.get("row", 0),
                        "深度": depth_fmt(d.get("depth")),
                        "旧值": fmt(d["old_val"]),
                        "新值": fmt(d["new_val"]),
                        "变化量": fmt(d["delta"]),
                        "变化率": pct_fmt(d.get("delta_pct")),
                        "输入": "✓" if d.get("is_input") else "",
                    })
                st.dataframe(rows, use_container_width=True, hide_index=True)
    
    elif group_mode == "按深度分组":
        depth_groups = {}
        for d in filtered_diffs:
            depth = d.get("depth", -1)
            depth_groups.setdefault(depth, []).append(d)
        
        for depth in sorted(depth_groups.keys()):
            items = depth_groups[depth]
            label = "修改参数" if depth == 0 else f"第{depth}层间接" if depth > 0 else "未知深度"
            with st.expander(f"🔗 {label} ({len(items)}个)", expanded=True):
                rows = []
                for d in items:
                    rows.append({
                        "指标": d["name"],
                        "sheet": d.get("sheet", ""),
                        "行号": d.get("row", 0),
                        "旧值": fmt(d["old_val"]),
                        "新值": fmt(d["new_val"]),
                        "变化量": fmt(d["delta"]),
                        "变化率": pct_fmt(d.get("delta_pct")),
                        "输入": "✓" if d.get("is_input") else "",
                    })
                st.dataframe(rows, use_container_width=True, hide_index=True)
    
    else:
        rows = []
        for d in filtered_diffs:
            rows.append({
                "指标": d["name"],
                "sheet": d.get("sheet", ""),
                "行号": d.get("row", 0),
                "深度": depth_fmt(d.get("depth")),
                "旧值": fmt(d["old_val"]),
                "新值": fmt(d["new_val"]),
                "变化量": fmt(d["delta"]),
                "变化率": pct_fmt(d.get("delta_pct")),
                "输入": "✓" if d.get("is_input") else "",
            })
        st.dataframe(rows, use_container_width=True, hide_index=True)

    import csv
    import io
    output = io.StringIO()
    fieldnames = ["指标", "sheet", "行号", "深度", "旧值", "新值", "变化量", "变化率", "输入"]
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for d in filtered_diffs:
        writer.writerow({
            "指标": d["name"],
            "sheet": d.get("sheet", ""),
            "行号": d.get("row", 0),
            "深度": depth_fmt(d.get("depth")),
            "旧值": fmt(d["old_val"]),
            "新值": fmt(d["new_val"]),
            "变化量": fmt(d["delta"]),
            "变化率": pct_fmt(d.get("delta_pct")),
            "输入": "是" if d.get("is_input") else "否",
        })
    st.download_button(
        "📥 下载差异报告 (CSV)",
        data=output.getvalue(),
        file_name=f"diff_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv",
        mime="text/csv",
    )


def _render_impact_preview():
    """显示影响预览树和可视化图（点击✓后触发）"""
    preview = st.session_state.get("impact_preview")
    if not preview:
        return

    changed_ind = next(
        (i for i in indicators if i["id"] == preview.get("ind_id")), None
    )
    nodes = preview.get("nodes", [])
    total = len(nodes)
    stats = preview.get("stats", {})
    error = preview.get("error")

    if error:
        st.error(f"查询出错: {error}")

    if not nodes:
        st.caption("⚠️ 该指标没有下游依赖关系")
        return

    max_depth = stats.get("max_depth", 0)
    sheets = stats.get("sheets", [])

    st.caption(f"最深 {max_depth} 层，影响 {total} 个指标，涉及 {len(sheets)} 个工作表")

    # 子标签：文本视图 | 图形视图
    sub_tab_text, sub_tab_graph = st.tabs(["📋 文本视图", "🕸 图形视图"])

    with sub_tab_text:
        # 按 depth 分组，用 markdown 直接列出（避免嵌套 expander）
        depth_groups: dict[int, list] = {}
        for n in nodes:
            depth_groups.setdefault(n["depth"], []).append(n)

        for depth in sorted(depth_groups.keys()):
            items = depth_groups[depth]
            depth_label = "直接依赖" if depth == 1 else f"第 {depth} 层间接"
            st.markdown(f"**深度 {depth} ({depth_label}) — {len(items)} 个**")
            cols = st.columns([4, 4, 4, 1])
            headers = ["工作表", "指标名称", "类型", ""]
            for h, c in zip(headers, cols):
                c.markdown(f"**{h}**")

            for n in items:
                sheet = n.get("sheet", "")
                name = n.get("name", "")
                is_input = "📥 输入" if n.get("is_input") else "📊 计算"
                cols = st.columns([4, 4, 4, 1])
                cols[0].markdown(f"`{sheet}`")
                cols[1].markdown(f"{name}")
                cols[2].markdown(f"{is_input}")
                cols[3].markdown("")

    with sub_tab_graph:
        if changed_ind and nodes:
            old_snapshot = st.session_state.get("_recalc_old_snapshot", {})
            try:
                html = _build_preview_graph(changed_ind, nodes, old_snapshot)
                html_fixed, init_error = _inject_graph_controls(html)
                st.components.v1.html(html_fixed, height=520, scrolling=True)
                if init_error:
                    st.warning(f"图形初始化问题: {init_error}。图谱可能显示不完整。")
                else:
                    st.caption("💡 重算完成后，影响图将显示实际变化值（点击「影响图」标签）")
            except Exception as e:
                st.error(f"图形渲染失败: {e}")
        else:
            st.caption("无影响数据可渲染图形")


# ═══════════════════════════════════════════════════════════════════════════════
# TRIAL RUN MANAGEMENT
# ═══════════════════════════════════════════════════════════════════════════════

def _render_trial_history():
    """渲染试算历史列表（上方区域，可折叠）"""
    if not task_id:
        return

    trials = ts.get_trials(task_id)
    trial_count = len(trials)
    
    with st.expander(f"📋 试算历史 ({trial_count} 条)", expanded=trial_count > 0 and trial_count <= 5):
        if not trials:
            st.caption("暂无试算记录。修改参数后点击「保存并重算」将创建第一条试算记录。")
            return

        trial_select_key = f"trial_select_{task_id}"
        compare_key = f"compare_trials_{task_id}"

        selected_for_compare = st.session_state.get(compare_key, [])

        cols_per_row = 5
        for i in range(0, len(trials), cols_per_row):
            row_trials = trials[i:i + cols_per_row]
            cols = st.columns(cols_per_row)
            for j, trial in enumerate(row_trials):
                with cols[j]:
                    trial_id = trial["id"]
                    trial_name = trial["name"]
                    created = trial["created_at"][:10] if trial["created_at"] else ""

                    is_selected = trial_id in selected_for_compare

                    with st.container(border=True):
                        name_key = f"trial_name_{trial_id}"
                        if st.session_state.get(name_key + "_editing"):
                            new_name = st.text_input("名称", value=trial_name, key=name_key, label_visibility="collapsed")
                            if st.button("✓", key=f"save_name_{trial_id}"):
                                ts.update_trial_name(trial_id, new_name)
                                st.session_state.pop(name_key + "_editing", None)
                                st.rerun()
                        else:
                            st.markdown(f"**{trial_name[:12]}{'...' if len(trial_name) > 12 else ''}**")
                            st.caption(created)

                        btn_cols = st.columns(4)
                        with btn_cols[0]:
                            if st.button("📂", key=f"load_{trial_id}", help="加载"):
                                _load_trial(trial_id)
                        with btn_cols[1]:
                            if st.button("✏️", key=f"edit_name_{trial_id}", help="重命名"):
                                st.session_state[name_key + "_editing"] = True
                                st.rerun()
                        with btn_cols[2]:
                            del_key = f"del_{trial_id}"
                            if st.button("🗑", key=del_key, help="删除"):
                                if st.session_state.get(f"confirm_del_{trial_id}"):
                                    ts.delete_trial(trial_id)
                                    st.session_state.pop(f"confirm_del_{trial_id}", None)
                                    st.rerun()
                                else:
                                    st.session_state[f"confirm_del_{trial_id}"] = True
                                    st.warning("再点删除")
                        with btn_cols[3]:
                            checkbox_key = f"cb_{trial_id}"
                            checked = st.checkbox("比", value=is_selected, key=checkbox_key, label_visibility="collapsed")
                            if checked and trial_id not in selected_for_compare:
                                selected_for_compare.append(trial_id)
                            elif not checked and trial_id in selected_for_compare:
                                selected_for_compare.remove(trial_id)

        st.session_state[compare_key] = selected_for_compare

        if len(selected_for_compare) >= 2:
            st.divider()
            if st.button("📊 生成比较汇总表", type="primary", key="gen_compare_btn"):
                st.session_state["_show_comparison"] = True
                st.rerun()


def _load_trial(trial_id: str):
    """加载试算记录：恢复参数到输入框，显示重算结果"""
    current_task_id = st.session_state.get("current_task_id")
    if not current_task_id:
        st.error("请先选择任务")
        return
    
    current_indicators = load_indicators(current_task_id)
    
    trial = ts.get_trial(trial_id)
    if not trial:
        st.error("试算不存在")
        return

    params = ts.get_params(trial_id)
    results = ts.get_results(trial_id)
    diffs_raw = ts.get_diffs(trial_id)

    st.session_state["loaded_trial_id"] = trial_id
    st.session_state["loaded_trial_name"] = trial["name"]

    param_changes = {}
    trial_old_values = {}
    for p in params:
        new_vals = p.get("new_values", [])
        old_vals = p.get("old_values", [])
        if new_vals:
            param_changes[p["indicator_id"]] = new_vals[0] if isinstance(new_vals, list) else new_vals
        if old_vals:
            trial_old_values[p["indicator_id"]] = old_vals[0] if isinstance(old_vals, list) else old_vals
    st.session_state["param_changes"] = {}  # 清空，表示没有新修改
    st.session_state["_trial_old_values"] = trial_old_values
    st.session_state["_trial_loaded"] = True

    diffs_enriched = []
    for d in diffs_raw:
        ind_id = d.get("indicator_id")
        ind_info = next((i for i in current_indicators if i["id"] == ind_id), {})
        diffs_enriched.append({
            "id": ind_id,
            "indicator_id": ind_id,
            "name": ind_info.get("name", ind_id),
            "sheet": d.get("sheet", ""),
            "row": d.get("row", 0),
            "old_val": d.get("old_val"),
            "new_val": d.get("new_val"),
            "delta": d.get("delta"),
            "delta_pct": d.get("delta_pct"),
            "depth": d.get("depth", -1),
            "is_input": ind_info.get("is_input", False),
            "formula_raw": ind_info.get("formula_raw", ""),
        })

    st.session_state["_recalc_new_values"] = results
    st.session_state["impact_diff"] = diffs_enriched
    st.session_state["_recalc_success"] = True
    st.session_state["_recalc_count"] = len(diffs_enriched)
    
    # 尝试生成影响图（取第一个修改的参数）
    if params:
        first_param = params[0]
        changed_ind_id = first_param["indicator_id"]
        changed_ind = next((i for i in current_indicators if i["id"] == changed_ind_id), None)
        if changed_ind:
            try:
                from src.graph.impact_analyzer import get_downstream_nodes
                downstream = get_downstream_nodes(current_task_id, changed_ind_id)
                if downstream:
                    # 使用 trial_old_values 作为原始值
                    old_snapshot = {}
                    for ind in current_indicators:
                        old_snapshot[ind["id"]] = [ind.get("value_year1")]
                    html = _build_impact_graph(changed_ind, downstream, results, old_snapshot)
                    st.session_state["impact_graph_html"] = html
                    st.session_state["impact_preview"] = {
                        "ind_id": changed_ind_id,
                        "nodes": downstream,
                        "stats": {},
                    }
            except Exception as e:
                st.session_state["impact_graph_html"] = None
                logger.warning(f"加载试算时生成影响图失败: {e}")

    st.success(f"✅ 已加载试算「{trial['name']}」")
    st.rerun()


def _render_trial_detail(trial_id: str):
    """渲染已加载试算的详情面板（右侧单一面板，不用tabs）"""
    current_task_id = st.session_state.get("current_task_id")
    if not current_task_id:
        st.error("请先选择任务")
        return
    
    current_indicators = load_indicators(current_task_id)
    
    trial = ts.get_trial(trial_id)
    if not trial:
        st.error("试算不存在")
        return

    params = ts.get_params(trial_id)
    diffs = ts.get_diffs(trial_id)
    
    st.markdown(f"### 📋 试算详情")
    
    with st.container(border=True):
        st.markdown(f"**{trial['name']}**")
        st.caption(f"创建时间: {trial['created_at'][:16] if trial['created_at'] else '未知'}")
        st.markdown(f"修改参数: **{len(params)}** 个  |  影响指标: **{len(diffs)}** 个")
    
    st.divider()
    
    st.markdown("#### 📝 参数修改列表")
    if params:
        for p in params:
            ind_id = p["indicator_id"]
            ind = next((i for i in current_indicators if i["id"] == ind_id), {})
            name = ind.get("name", ind_id)
            old_vals = p.get("old_values", [])
            new_vals = p.get("new_values", [])
            old_v = old_vals[0] if old_vals else "—"
            new_v = new_vals[0] if new_vals else "—"
            st.markdown(f"**{name}**  `{old_v}` → `{new_v}`")
    else:
        st.caption("无参数修改记录")
    
    st.divider()
    
    st.markdown("#### 📊 差异报告")
    if diffs:
        diffs_by_sheet = ts.get_diffs_by_sheet(trial_id)
        for sheet, items in sorted(diffs_by_sheet.items()):
            with st.expander(f"📄 {sheet} ({len(items)}个)", expanded=len(items) <= 10):
                rows = []
                for d in items:
                    ind_id = d.get("indicator_id")
                    ind = next((i for i in current_indicators if i["id"] == ind_id), {})
                    rows.append({
                        "指标": ind.get("name", ind_id),
                        "旧值": _fmt_val(d.get("old_val")),
                        "新值": _fmt_val(d.get("new_val")),
                        "变化量": _fmt_val(d.get("delta")),
                        "变化率": _fmt_pct(d.get("delta_pct")),
                    })
                st.dataframe(rows, use_container_width=True, hide_index=True)
    else:
        st.caption("无差异记录")
    
    st.divider()
    
    st.markdown("#### 🕘 操作")
    col_close, col_export = st.columns(2)
    with col_close:
        if st.button("↩ 卸载此试算", key="unload_trial_btn"):
            st.session_state.pop("loaded_trial_id", None)
            st.session_state.pop("loaded_trial_name", None)
            st.session_state.pop("_trial_loaded", None)
            st.session_state.pop("_trial_old_values", None)
            st.session_state.pop("param_changes", None)
            st.session_state.pop("_recalc_new_values", None)
            st.session_state.pop("impact_diff", None)
            st.session_state.pop("impact_graph_html", None)
            st.session_state.pop("impact_preview", None)
            st.rerun()
    with col_export:
        if st.button("📥 导出Excel", key="export_trial_btn"):
            _export_trial_to_excel(trial_id)


def _fmt_val(v) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:.6g}"
    return str(v)


def _fmt_pct(p) -> str:
    if p is None:
        return "—"
    return f"{p:+.2f}%"


def _export_trial_to_excel(trial_id: str):
    """导出试算结果为Excel"""
    try:
        import io
        import pandas as pd
        
        current_task_id = st.session_state.get("current_task_id")
        if not current_task_id:
            return
        current_indicators = load_indicators(current_task_id)
        
        trial = ts.get_trial(trial_id)
        params = ts.get_params(trial_id)
        diffs = ts.get_diffs(trial_id)
        
        params_rows = []
        for p in params:
            ind_id = p["indicator_id"]
            ind = next((i for i in current_indicators if i["id"] == ind_id), {})
            params_rows.append({
                "指标": ind.get("name", ind_id),
                "indicator_id": ind_id,
                "旧值": p.get("old_values", [])[0] if p.get("old_values") else None,
                "新值": p.get("new_values", [])[0] if p.get("new_values") else None,
            })
        
        diffs_rows = []
        for d in diffs:
            ind_id = d.get("indicator_id")
            ind = next((i for i in current_indicators if i["id"] == ind_id), {})
            diffs_rows.append({
                "指标": ind.get("name", ind_id),
                "sheet": d.get("sheet", ""),
                "旧值": d.get("old_val"),
                "新值": d.get("new_val"),
                "变化量": d.get("delta"),
                "变化率": d.get("delta_pct"),
            })
        
        output = io.BytesIO()
        with pd.ExcelWriter(output, engine="xlsxwriter") as writer:
            pd.DataFrame(params_rows).to_excel(writer, sheet_name="参数修改", index=False)
            pd.DataFrame(diffs_rows).to_excel(writer, sheet_name="差异报告", index=False)
        output.seek(0)
        
        st.download_button(
            "📥 下载Excel",
            data=output,
            file_name=f"trial_{trial['name']}_{trial['created_at'][:10]}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except ImportError:
        st.warning("需要安装 pandas 和 xlsxwriter")


def _render_comparison_table():
    """渲染多试算比较汇总表（按sheet分组）"""
    if not st.session_state.get("_show_comparison"):
        return
    
    current_task_id = st.session_state.get("current_task_id")
    if not current_task_id:
        return
    current_indicators = load_indicators(current_task_id)

    compare_key = f"compare_trials_{current_task_id}"
    selected_ids = st.session_state.get(compare_key, [])
    if len(selected_ids) < 2:
        return

    st.markdown("### 📊 试算比较汇总表")
    st.caption(f"比较 {len(selected_ids)} 条试算记录")

    trial_names = {}
    for tid in selected_ids:
        trial = ts.get_trial(tid)
        trial_names[tid] = trial["name"] if trial else tid[:8]

    comparison_by_sheet = ts.get_comparison_by_sheet(selected_ids)

    if not comparison_by_sheet:
        st.info("所选试算记录无差异可比较")
        return

    for sheet, items in sorted(comparison_by_sheet.items()):
        with st.expander(f"📄 {sheet} ({len(items)} 个指标)", expanded=True):
            rows = []
            for item in items:
                row = {
                    "指标": next((i.get("name", item["indicator_id"]) for i in current_indicators if i["id"] == item["indicator_id"]), item["indicator_id"]),
                    "行号": item.get("row", 0),
                }
                for tid in selected_ids:
                    t_data = item["trials"].get(tid, {})
                    row[f"{trial_names[tid]} 新值"] = t_data.get("new_val", "—")
                    row[f"{trial_names[tid]} 变化率"] = t_data.get("delta_pct", "—")
                rows.append(row)
            st.dataframe(rows, use_container_width=True, hide_index=True)

    _render_comparison_export(selected_ids, trial_names, comparison_by_sheet, current_indicators)


def _render_comparison_export(trial_ids: list[str], trial_names: dict, comparison_by_sheet: dict, current_indicators: list):
    """导出比较汇总表为Excel"""
    try:
        import io
        import pandas as pd

        all_rows = []
        for sheet, items in comparison_by_sheet.items():
            for item in items:
                row = {
                    "sheet": sheet,
                    "指标": next((i.get("name", item["indicator_id"]) for i in current_indicators if i["id"] == item["indicator_id"]), item["indicator_id"]),
                    "行号": item.get("row", 0),
                }
                for tid in trial_ids:
                    t_data = item["trials"].get(tid, {})
                    row[f"{trial_names[tid]}_新值"] = t_data.get("new_val")
                    row[f"{trial_names[tid]}_变化率"] = t_data.get("delta_pct")
                all_rows.append(row)

        df = pd.DataFrame(all_rows)

        output = io.BytesIO()
        with pd.ExcelWriter(output, engine="xlsxwriter") as writer:
            df.to_excel(writer, sheet_name="比较汇总", index=False)
        output.seek(0)

        st.download_button(
            "📥 导出 Excel",
            data=output,
            file_name=f"trial_comparison_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except ImportError:
        st.warning("需要安装 pandas 和 xlsxwriter 才能导出 Excel")


def _inject_graph_controls(html: str) -> tuple[str, str]:
    """
    向 pyvis 生成的 HTML 中注入缩放控制栏和全屏支持。

    Returns: (html, error_message) — error_message 为空表示成功
    """
    import os as _os
    import re as _re
    errors: list[str] = []

    # ── 步骤 0: 修复 pyvis HTML 中的相对路径和无效 CDN ─────────────────────────────
    try:
        import pyvis as _pyvis

        # 修复 1: 内联 utils.js（消除相对路径 404 导致 vis-network 灰屏）
        _utils_path = _os.path.join(_os.path.dirname(_pyvis.__file__), 'lib', 'bindings', 'utils.js')
        if _os.path.exists(_utils_path):
            _utils_raw = open(_utils_path, encoding='utf-8').read()
            _utils_safe = _utils_raw.replace('</script>', '<\\/script>')
            # 尝试多种可能的 script 标签格式
            _patterns = [
                r'<script\s+src="lib/bindings/utils\.js"></script>',
                r'<script\s+[^>]*?src="[^"]*?utils\.js"[^>]*></script>',
                r'<script\s+[^>]*?src="[^"]*?utils\.js"[^>]*/?\s*>',
            ]
            _matched = False
            for _pat in _patterns:
                _replaced = _re.sub(_pat, '<script>' + _utils_safe + '</script>', html, count=1)
                if _replaced != html:
                    html = _replaced
                    _matched = True
                    break
            if not _matched:
                errors.append("未找到 utils.js 引用（pyvis 版本可能已变化）")
        else:
            errors.append(f"utils.js 不存在: {_utils_path}")

        # 修复 2: 删除所有无效的 node_modules 引用（会404）
        html = _re.sub(r'<script[^>]*src="[^"]*node_modules[^"]*"[^>]*>[\s]*</script>', '', html)
        html = _re.sub(r'<script[^>]*src="[^"]*node_modules[^"]*"[^>]*/?\s*>', '', html)
        html = _re.sub(r'<link[^>]*href="[^"]*node_modules[^"]*"[^>]*/?\s*>', '', html)
        logger.info("[graph] 删除了 node_modules 引用")

        # 修复 3: 删除无效的 vis-network CSS CDN（vis-network 9.x 没有 CSS 文件）
        _before_len = len(html)
        html = _re.sub(
            r'<link\s+[^>]*vis-network[^>]*?\.css[^>]*?(?:/>|></link>)',
            '', html, count=1
        )
        if len(html) < _before_len:
            logger.info("[graph] 删除了不存在的 vis-network CSS 引用")

        # 修复 4: 删除 bootstrap 引用（不必要且可能阻塞）
        html = _re.sub(r'<script[^>]*bootstrap[^>]*>[\s]*</script>', '', html)
        html = _re.sub(r'<link[^>]*bootstrap[^>]*/?\s*>', '', html)
        logger.info("[graph] 删除了 bootstrap 引用")

    except Exception as _e:
        errors.append(f"pyvis 修复失败: {_e}")

    # ── 步骤 1: 直接修改 options 对象中的 physics 配置 ─────────────────────────────
    # 方案A: 在 new vis.Network 之前注入覆盖语句（当前方案）
    # 方案B: 直接替换 options 对象中的 physics 定义（更可靠）
    #
    # 使用方案B：直接替换 options 内部的 physics 定义
    # 这样可以确保 physics 从一开始就是 disabled，而不是运行时覆盖

    # 方法1: 替换整个 physics 配置块
    _physics_block_pattern = _re.compile(
        r'"physics"\s*:\s*\{[^}]*"stabilization"[^}]*\{[^}]*\}[^}]*\}'
    )
    _physics_block_match = _physics_block_pattern.search(html)
    if _physics_block_match:
        orig_block = _physics_block_match.group(0)
        # 替换为禁用的配置
        new_block = '"physics": {"enabled": false, "stabilization": {"enabled": false}}'
        html = html.replace(orig_block, new_block, 1)
        logger.info(f"[graph] physics block replaced: {orig_block[:50]}... -> {new_block}")
    else:
        # 方法2: fallback - 在 network 创建前注入
        _network_pattern = _re.compile(
            r'network\s*=\s*new\s+vis\.Network\s*\(\s*container\s*,\s*data\s*,\s*options\s*\)\s*;'
        )
        _network_match = _network_pattern.search(html)
        if _network_match:
            orig_text = _network_match.group(0)
            replacement = "options.physics={enabled:false, stabilization:{enabled:false}};\n                  " + orig_text
            html = html.replace(orig_text, replacement, 1)
            logger.info("[graph] physics disabled via injection before Network()")
        else:
            errors.append("未找到 vis.Network 初始化调用（正则匹配失败）")

    # 暴露 window.network（通过替换 drawGraph(); 调用处）
    # 注意：drawGraph(); 之后注入脚本不能包装在 <script> 中，需直接替换
    _drawgraph_pattern = _re.compile(r'drawGraph\s*\(\s*\)\s*;')
    _drawgraph_match = _drawgraph_pattern.search(html)
    if _drawgraph_match:
        orig_call = _drawgraph_match.group(0)
        new_call = "window.network = drawGraph();"
        html = html.replace(orig_call, new_call, 1)
        logger.info("[graph] window.network exposed")
    else:
        errors.append("未找到 drawGraph(); 初始化调用")

    # ── 步骤 2: 控制栏 UI（包含全屏按钮） ─────────────────────────────────────────
    controls_html = """
    <style>
      #__graph_ctrl {
        position: sticky; top: 0; z-index: 999;
        display: flex; align-items: center; gap: 8px;
        background: #161b22; padding: 8px 12px;
        border-bottom: 1px solid #30363d;
        font-family: system-ui, sans-serif; font-size: 13px;
        overflow: hidden; flex-shrink: 0;
      }
      #__graph_ctrl button {
        background: #21262d; color: #e6edf3; border: 1px solid #30363d;
        border-radius: 4px; padding: 3px 10px; cursor: pointer;
        font-size: 16px; line-height: 1;
      }
      #__graph_ctrl button:hover { background: #30363d; }
      #__graph_ctrl button:disabled { opacity: 0.4; cursor: not-allowed; }
      #__graph_ctrl button#__btn_fullscreen {
        margin-left: 4px; font-size: 15px;
        background: #1158c7; border-color: #1f6feb;
      }
      #__graph_ctrl button#__btn_fullscreen:hover { background: #1f6feb; }
      #__graph_ctrl span { color: #8b949e; font-size: 12px; white-space: nowrap; }
      #__graph_ctrl input[type=range] {
        -webkit-appearance: none; width: 120px; height: 4px;
        background: #30363d; border-radius: 2px; outline: none; cursor: pointer;
      }
      #__graph_ctrl input[type=range]::-webkit-slider-thumb {
        -webkit-appearance: none; width: 12px; height: 12px;
        background: #58a6ff; border-radius: 50%;
      }
      #__node_detail {
        position: fixed; bottom: 20px; right: 20px; z-index: 1000;
        background: #21262d; border: 1px solid #30363d; border-radius: 8px;
        padding: 12px 16px; max-width: 320px; font-family: system-ui, sans-serif;
        color: #e6edf3; display: none; box-shadow: 0 4px 12px rgba(0,0,0,0.3);
      }
      #__node_detail h4 { margin: 0 0 8px; font-size: 14px; color: #58a6ff; }
      #__node_detail p { margin: 4px 0; font-size: 12px; color: #8b949e; }
      #__node_detail .value { color: #3fb950; font-weight: bold; }
      #__node_detail .close-btn {
        position: absolute; top: 8px; right: 8px;
        background: none; border: none; color: #8b949e; cursor: pointer;
        font-size: 16px; padding: 0;
      }
      #__node_detail .close-btn:hover { color: #f85149; }
    </style>
    <div id="__graph_ctrl">
      <span>Zoom:</span>
      <button id="__btn_zoomout" title="Zoom Out" onclick="window.__gz(-0.15)">-</button>
      <button id="__btn_zoomin"  title="Zoom In" onclick="window.__gz(0.15)">+</button>
      <button id="__btn_fit"     title="Reset View" onclick="window.__gr()">R</button>
      <input type="range" id="__zoom_slider" min="10" max="200" value="100"
             oninput="window.__zs(this.value/100)" title="Zoom Ratio" />
      <span id="__zlabel">100%</span>
      <span id="__status" style="margin-left:8px; color:#8b949e; font-size:11px;">Loading...</span>
      <button id="__btn_collapse" title="Collapse Branch" onclick="window.__collapseSelected()">⌄</button>
      <button id="__btn_expand" title="Expand Branch" onclick="window.__expandSelected()">⌃</button>
      <button id="__btn_fullscreen" title="Fullscreen" onclick="window.__toggleFs()">[]</button>
      <span style="margin-left:auto; color:#8b949e; font-size:11px;">
        Click node for details | Ctrl+Click to highlight
      </span>
    </div>
    <div id="__node_detail">
      <button class="close-btn" onclick="window.__hideDetail()">×</button>
      <h4 id="__detail_title">节点详情</h4>
      <p id="__detail_sheet">sheet: —</p>
      <p id="__detail_row">行号: —</p>
      <p id="__detail_formula">公式: —</p>
      <p id="__detail_delta">变化量: —</p>
      <p id="__detail_pct">变化率: —</p>
      <p id="__detail_depth">深度: —</p>
      <p id="__detail_unit">单位: —</p>
      <p id="__detail_type">类型: —</p>
    </div>
    """

    # ── 步骤 3: 控制脚本（等待 network 就绪 + 全屏 API） ──────────────────────────
    # 核心改进：
    # 1. 轮询 network 就绪（最多 10 秒）
    # 2. 如果 vis-network CDN 加载失败（404/网络问题），检测到 canvas 为空时显示明确错误
    # 3. 全屏使用 window.frameElement（无需跨域查询父文档 ID）
    script_extra = """
    <script>
    (function() {
      var _net = null;
      var _ready = false;
      var _pollCount = 0;
      var _origParent = null;
      var _origNext = null;
      var _origWidth = null;
      var _origHeight = null;
      var _isFs = false;
      var _selectedNode = null;
      var _collapsedNodes = {};
      var _originalEdges = [];

      function _setStatus(msg, color) {
        var st = document.getElementById('__status');
        if (st) { st.textContent = msg; st.style.color = color || '#8b949e'; }
      }

      function _initControls() {
        _net = window.network;
        if (!_net) {
          return false;
        }

        _originalEdges = _net.body.data.edges.get();

        _net.on('zoom', function() {
          var scale = _net.getScale();
          var pct = Math.round(scale * 100);
          var sl = document.getElementById('__zoom_slider');
          var lb = document.getElementById('__zlabel');
          if (sl) sl.value = pct;
          if (lb) lb.textContent = pct + '%';
        });

        _net.on('click', function(params) {
          if (params.nodes.length > 0) {
            var nodeId = params.nodes[0];
            var node = _net.body.data.nodes.get(nodeId);
            if (node) {
              window.__showDetail(node);
              _selectedNode = nodeId;
              if (params.event.ctrlKey) {
                window.__highlightEdges(nodeId);
              }
            }
          } else {
            window.__hideDetail();
            window.__resetEdgeColors();
            _selectedNode = null;
          }
        });

        var scale = _net.getScale();
        var pct = Math.round(scale * 100);
        var sl = document.getElementById('__zoom_slider');
        var lb = document.getElementById('__zlabel');
        if (sl) sl.value = pct;
        if (lb) lb.textContent = pct + '%';
        _setStatus('Connected', '#3fb950');

        _ready = true;
        return true;
      }

      window.__showDetail = function(node) {
        var el = document.getElementById('__node_detail');
        if (!el) return;
        var title = node.label ? node.label.split('\\n')[0] : node.id;
        document.getElementById('__detail_title').textContent = title || node.id;
        var info = node.title ? node.title.split('\\n') : [];
        info.forEach(function(line) {
          var parts = line.split(': ');
          if (parts.length >= 2) {
            var key = parts[0].trim();
            var val = parts.slice(1).join(': ').trim();
            var map = {
              'sheet': '__detail_sheet',
              '行号': '__detail_row',
              '公式': '__detail_formula',
              '变化量': '__detail_delta',
              '变化率': '__detail_pct',
              '深度': '__detail_depth',
              '单位': '__detail_unit',
              '类型': '__detail_type'
            };
            var elemId = map[key];
            if (elemId) {
              var elem = document.getElementById(elemId);
              if (elem) elem.innerHTML = '<span class="value">' + val + '</span>';
            }
          }
        });
        el.style.display = 'block';
      };

      window.__hideDetail = function() {
        var el = document.getElementById('__node_detail');
        if (el) el.style.display = 'none';
      };

      window.__highlightEdges = function(nodeId) {
        if (!_net) return;
        var edges = _net.body.data.edges.get();
        var highlighted = [];
        edges.forEach(function(e) {
          if (e.from === nodeId || e.to === nodeId) {
            highlighted.push({id: e.id, color: {color: '#58a6ff'}, width: 3});
          } else {
            highlighted.push({id: e.id, color: {color: '#30363d'}, width: 1});
          }
        });
        _net.body.data.edges.update(highlighted);
      };

      window.__resetEdgeColors = function() {
        if (!_net) return;
        _net.body.data.edges.update(_originalEdges);
      };

      window.__collapseSelected = function() {
        if (!_net || !_selectedNode) return;
        var children = [];
        _originalEdges.forEach(function(e) {
          if (e.from === _selectedNode) children.push(e.to);
        });
        if (children.length === 0) return;
        var updates = children.map(function(c) {
          _collapsedNodes[c] = true;
          return {id: c, hidden: true};
        });
        _net.body.data.nodes.update(updates);
        _net.redraw();
      };

      window.__expandSelected = function() {
        if (!_net) return;
        var hiddenIds = Object.keys(_collapsedNodes);
        if (hiddenIds.length === 0) return;
        var updates = hiddenIds.map(function(id) {
          delete _collapsedNodes[id];
          return {id: id, hidden: false};
        });
        _net.body.data.nodes.update(updates);
        _net.redraw();
      };

      window.__gz = function(delta) {
        if (!_net) { _setStatus('Network not ready', '#f85149'); return; }
        var scale = _net.getScale();
        var newScale = Math.max(0.05, Math.min(5, scale + delta * scale));
        _net.moveTo({ scale: newScale, animation: { duration: 150, easingFunction: 'easeInOutQuad' } });
        var pct = Math.round(newScale * 100);
        var sl = document.getElementById('__zoom_slider');
        var lb = document.getElementById('__zlabel');
        if (sl) sl.value = pct;
        if (lb) lb.textContent = pct + '%';
      };

      window.__gr = function() {
        if (!_net) { _setStatus('Network not ready', '#f85149'); return; }
        _net.fit({ animation: { duration: 300, easingFunction: 'easeInOutQuad' } });
        var scale = _net.getScale();
        var pct = Math.round(scale * 100);
        var sl = document.getElementById('__zoom_slider');
        var lb = document.getElementById('__zlabel');
        if (sl) sl.value = pct;
        if (lb) lb.textContent = pct + '%';
      };

      window.__zs = function(scale) {
        if (!_net) { _setStatus('Network not ready', '#f85149'); return; }
        _net.moveTo({ scale: scale, animation: { duration: 150, easingFunction: 'easeInOutQuad' } });
        var lb = document.getElementById('__zlabel');
        if (lb) lb.textContent = Math.round(scale * 100) + '%';
      };

      // 滚轮缩放（仅在画布区域内响应）
      document.addEventListener('wheel', function(e) {
        var t = e.target;
        while (t && t.id !== 'mynetwork' && t.tagName !== 'BODY') t = t.parentElement;
        if (t && t.id === 'mynetwork') { e.preventDefault(); window.__gz(e.deltaY > 0 ? -0.15 : 0.15); }
      }, { passive: false });

      // ── 全屏 API ──────────────────────────────────────────────────────────────
      // 全屏方案：将 iframe 铺满整个视口，同时更新内部容器尺寸
      function _getIframe() {
        if (window.frameElement) return window.frameElement;
        try {
          var iframes = parent.document.querySelectorAll('iframe');
          for (var i = 0; i < iframes.length; i++) {
            if (iframes[i].contentWindow === window) return iframes[i];
          }
        } catch(e) {}
        return null;
      }

      function _resizeContainer(fullscreen) {
        // 更新 #mynetwork 容器的尺寸
        var container = document.getElementById('mynetwork');
        if (!container) return;

        if (fullscreen) {
          container.style.width = '100vw';
          container.style.height = '100vh';
        } else {
          container.style.width = '100%';
          container.style.height = '520px';
        }
      }

      window.__toggleFs = function() {
        var iframe = _getIframe();
        if (!iframe) {
          _setStatus('Fullscreen unavailable', '#f85149');
          return;
        }

        if (!_isFs) {
          // 进入全屏
          _origWidth  = iframe.style.width || '100%';
          _origHeight = iframe.style.height || '520px';

          iframe.style.position = 'fixed';
          iframe.style.top      = '0';
          iframe.style.left     = '0';
          iframe.style.width    = '100vw';
          iframe.style.height   = '100vh';
          iframe.style.zIndex   = '999999';
          iframe.style.border   = 'none';
          iframe.style.background = '#0d1117';

          // 同步更新内部容器
          _resizeContainer(true);

          var btn = document.getElementById('__btn_fullscreen');
          if (btn) { btn.textContent = 'X'; btn.title = 'Exit fullscreen'; }

          _isFs = true;

          // 延长等待时间确保DOM更新完成
          setTimeout(function() {
            if (_net) {
              _net.fit({ animation: { duration: 300 } });
              _setStatus('Fullscreen', '#3fb950');
            }
          }, 100);
        } else {
          // 退出全屏
          iframe.style.position = '';
          iframe.style.width    = _origWidth;
          iframe.style.height   = _origHeight;
          iframe.style.zIndex   = '';
          iframe.style.border   = '';
          iframe.style.background = '';

          // 同步更新内部容器
          _resizeContainer(false);

          var btn = document.getElementById('__btn_fullscreen');
          if (btn) { btn.textContent = '[]'; btn.title = 'Fullscreen'; }

          _isFs = false;

          setTimeout(function() {
            if (_net) _net.fit({ animation: { duration: 300 } });
            _setStatus(_ready ? 'Connected' : 'Not ready', _ready ? '#3fb950' : '#f85149');
          }, 100);
        }
      };

      // 轮询等待 network 就绪（最多 10 秒 = 200 次 x 50ms）
      function _poll() {
        _pollCount++;
        if (_initControls()) return;
        if (_pollCount > 200) {
          // 超时：检查是否是 vis-network CDN 加载失败
          var canvas = document.querySelector('#mynetwork canvas');
          var scriptCount = document.querySelectorAll('script[src*="vis"]').length;
          _setStatus('Init timeout (' + _pollCount + ')', '#f85149');
          console.warn('[graph] Timeout. Canvas:', canvas ? 'found' : 'missing', 'Scripts:', scriptCount);
          return;
        }
        setTimeout(_poll, 50);
      }

      // 页面加载后开始轮询
      if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', _poll);
      } else {
        _poll();
      }
    })();
    </script>
    """

    # 注入控制栏（在 body 开头）
    html = html.replace('<body>', '<body>' + controls_html, 1)
    # 注入控制脚本（在 </body> 之前）
    html = html.replace('</body>', script_extra + '</body>', 1)

    error_msg = "; ".join(errors) if errors else ""
    return html, error_msg


def _build_preview_graph(changed_ind: dict, downstream: list[dict], old_snapshot: dict) -> str:
    """
    用 pyvis 渲染影响预览图（在重算之前调用）。
    使用 old_snapshot 中的原始值作为占位符，节点大小基于影响深度。
    """
    from pyvis.network import Network

    def to_float(v):
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return float(v)
        if isinstance(v, str):
            try:
                return float(v)
            except (ValueError, TypeError):
                return None
        return None

    net = Network(height="520px", width="100%", directed=True, bgcolor="#0d1117", font_color="white")
    net.toggle_physics(False)
    net.set_options("""
    {
      "layout": { "hierarchical": { "enabled": true, "direction": "LR", "sortMethod": "directed", "levelSeparation": 180, "nodeSpacing": 80 } },
      "physics": { "enabled": false },
      "edges": { "smooth": { "enabled": true, "type": "cubicBezier", "forceDirection": "horizontal" } }
    }
    """)

    changed_id = changed_ind["id"]
    changed_name = changed_ind.get("name", "未知")

    orig_val = to_float(old_snapshot.get(changed_id, [None])[0])
    label = f"🔴 {changed_name}"
    if orig_val is not None:
        label += f"\n原始: {orig_val:.4g}"
    net.add_node(changed_id, label=label,
                 color="#e74c3c", size=35,
                 title=f"修改的参数: {changed_name}（重算后显示变化值）",
                 level=0)

    DEPTH_COLORS = {
        1: "#e67e22",
        2: "#f39c12",
        3: "#27ae60",
        4: "#2980b9",
    }
    def depth_color(d: int) -> str:
        return DEPTH_COLORS.get(d, "#95a5a6")

    for node in downstream:
        node_id = node["id"]
        node_name = node.get("name", node_id)
        depth = node.get("depth", 1)

        old_v = to_float(old_snapshot.get(node_id, [None])[0])
        label_parts = [node_name]
        if old_v is not None:
            label_parts.append(f"原始:{old_v:.4g}")
        label_str = "\n".join(label_parts)

        size = max(12, 30 - depth * 4)

        net.add_node(node_id, label=label_str,
                     color=depth_color(depth),
                     size=size,
                     title=f"{node_name}\n影响深度: {depth}\n原始值: {old_v}",
                     level=depth)

        net.add_edge(changed_id, node_id, color="#aaaaaa", arrows="to")

    return net.generate_html()


def _build_impact_graph(changed_ind: dict, downstream: list[dict], new_values: dict, old_snapshot: dict) -> str:
    """用 pyvis 渲染影响子图（重算后调用），节点按变化方向着色，支持交互"""
    from pyvis.network import Network

    def to_float(v):
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return float(v)
        if isinstance(v, str):
            try:
                return float(v)
            except (ValueError, TypeError):
                return None
        return None

    net = Network(height="520px", width="100%", directed=True, bgcolor="#0d1117", font_color="white")
    net.toggle_physics(False)
    net.set_options("""
    {
      "layout": { "hierarchical": { "enabled": true, "direction": "LR", "sortMethod": "directed", "levelSeparation": 180, "nodeSpacing": 80 } },
      "physics": { "enabled": false },
      "edges": { "smooth": { "enabled": true, "type": "cubicBezier", "forceDirection": "horizontal" } }
    }
    """)

    changed_id = changed_ind["id"]
    changed_name = changed_ind.get("name", "未知")
    changed_row = changed_ind.get("row", 0)
    changed_sheet = changed_ind.get("sheet", "")
    changed_formula = changed_ind.get("formula_raw", "")
    changed_unit = changed_ind.get("unit", "")

    new_val_changed = to_float(new_values.get(changed_id, [None])[0])
    old_val_changed = to_float(old_snapshot.get(changed_id, [None])[0])
    delta_changed = (new_val_changed - old_val_changed) if (old_val_changed is not None and new_val_changed is not None) else None
    delta_pct_changed = (delta_changed / abs(old_val_changed) * 100) if (old_val_changed and delta_changed) else None
    
    if delta_changed is not None:
        sign = "+" if delta_changed > 0 else ""
        label = f"🔴 {changed_name}\n{sign}{delta_changed:.4g}"
        node_color = "#2ecc71" if delta_changed > 0 else "#e74c3c"
    else:
        label = f"🔴 {changed_name}"
        node_color = "#e74c3c"

    delta_pct_str = f"{delta_pct_changed:+.2f}%" if delta_pct_changed is not None else "N/A"
    title_detail = f"{changed_name}\\n" \
                   f"sheet: {changed_sheet}\\n" \
                   f"行号: {changed_row}\\n" \
                   f"公式: {changed_formula[:50] if changed_formula else '无'}\\n" \
                   f"变化量: {delta_changed}\\n" \
                   f"变化率: {delta_pct_str}\\n" \
                   f"深度: 0 (参数)\\n" \
                   f"单位: {changed_unit}\\n" \
                   f"类型: 输入参数"

    net.add_node(changed_id, label=label,
                 color=node_color, size=35,
                 title=title_detail,
                 level=0)

    node_data_map = {}
    for node in downstream:
        node_id = node["id"]
        node_name = node.get("name", node_id)
        node_row = node.get("row", 0)
        node_sheet = node.get("sheet", "")
        node_depth = node.get("depth", 1)
        
        ind_info = next((i for i in indicators if i["id"] == node_id), {})
        node_formula = ind_info.get("formula_raw", "")
        node_unit = ind_info.get("unit", "")
        node_is_input = ind_info.get("is_input", False)

        old_v = to_float(old_snapshot.get(node_id, [None])[0])
        new_v = to_float(new_values.get(node_id, [None])[0])
        delta = (new_v - old_v) if (old_v is not None and new_v is not None) else None
        delta_pct = (delta / abs(old_v) * 100) if (old_v and delta) else None

        if delta is not None:
            sign = "+" if delta > 0 else ""
            label_str = f"{node_name}\n{sign}{delta:.4g}"
            node_color = "#2ecc71" if delta > 0 else "#e74c3c"
        else:
            label_str = node_name
            node_color = "#95a5a6"

        size = 20
        if delta is not None and old_v and old_v != 0:
            size = min(45, max(15, 20 + abs(delta_pct or 0) / 2))

        delta_pct_str = f"{delta_pct:+.2f}%" if delta_pct is not None else "N/A"
        title_detail = f"{node_name}\\n" \
                       f"sheet: {node_sheet}\\n" \
                       f"行号: {node_row}\\n" \
                       f"公式: {node_formula[:50] if node_formula else '无'}\\n" \
                       f"变化量: {delta}\\n" \
                       f"变化率: {delta_pct_str}\\n" \
                       f"深度: {node_depth}\\n" \
                       f"单位: {node_unit}\\n" \
                       f"类型: {'输入参数' if node_is_input else '计算结果'}"

        net.add_node(node_id, label=label_str,
                     color=node_color, size=size,
                     title=title_detail,
                     level=node_depth)

        net.add_edge(changed_id, node_id, color="#aaaaaa", arrows="to", width=1.5)
        
        node_data_map[node_id] = {
            "name": node_name,
            "sheet": node_sheet,
            "row": node_row,
            "formula": node_formula,
            "delta": delta,
            "delta_pct": delta_pct,
            "depth": node_depth,
            "unit": node_unit,
            "is_input": node_is_input,
        }

    st.session_state["_impact_node_data"] = node_data_map
    st.session_state["_impact_changed_id"] = changed_id

    return net.generate_html()


def _do_restore_original():
    snapshot = ts.get_snapshot(task_id)
    if not snapshot:
        st.warning("没有找到原始快照。")
        return

    try:
        from src.graph.loader import GraphLoader
        with GraphLoader(
            config.NEO4J_URI,
            config.NEO4J_USER,
            config.NEO4J_PASSWORD,
            task_id=task_id,
        ) as loader:
            loader.update_indicator_values(snapshot)

        st.session_state.param_changes = {}
        st.session_state.pop("_snapshot_shown", None)
        st.session_state.pop("loaded_trial_id", None)
        st.session_state.pop("loaded_trial_name", None)
        st.session_state.pop("_recalc_new_values", None)
        st.session_state.pop("impact_diff", None)

        st.success("✅ 已恢复到原始值，Neo4j 已更新！")
        st.cache_data.clear()
        st.rerun()

    except Exception as e:
        st.error(f"恢复失败: {e}")


# ═══════════════════════════════════════════════════════════════════════════════
# PAGE RENDER
# ═══════════════════════════════════════════════════════════════════════════════

st.title("✏️ 修改参数值")

# ── 任务选择器放在页面顶部（不放在列中，避免被左侧编辑器阻塞）──────────────
st.markdown("#### 📁 选择任务")
all_tasks = tm.list_tasks()
done_tasks = [t for t in all_tasks if t.step3.status == "done"]

if not done_tasks:
    st.info("还没有已完成 Step 3 的任务。")
    if st.button("➕ 新建任务"):
        st.switch_page("pages/1_task_list.py")
else:
    task_options = {t.task_id: f"{t.name} ({t.step3.status})" for t in done_tasks}
    options = ["— 请选择任务 —"] + list(task_options.values())
    keys = [None] + list(task_options.keys())
    
    current_idx = keys.index(task_id) if task_id in task_options else 0
    
    selected_label = st.selectbox(
        "任务",
        options=options,
        index=current_idx,
        label_visibility="collapsed",
    )
    
    # 解析选择（不使用 key，不删除任何 session_state，不调用 rerun）
    if selected_label != "— 请选择任务 —":
        new_task_id = keys[options.index(selected_label)]
        if new_task_id != task_id:
            for k in ["param_changes", "impact_preview", "impact_diff", "impact_graph_html", "_recalc_running", "_recalc_thread", "_recalc_success", "_recalc_error", "_recalc_msgs", "loaded_trial_id", "loaded_trial_name", "_show_comparison", "_trial_loaded", "_trial_old_values", "_recalc_new_values"]:
                st.session_state.pop(k, None)
            compare_key = f"compare_trials_{task_id}"
            st.session_state.pop(compare_key, None)
            st.session_state["current_task_id"] = new_task_id

task_id = st.session_state.get("current_task_id")

if task_id:
    _render_trial_history()
    _render_comparison_table()

st.divider()

task_id = st.session_state.get("current_task_id")
if task_id:
    meta = tm.get_task(task_id)
    if not meta:
        st.error("任务不存在")
        st.stop()
    indicators = load_indicators(task_id)
    sheet_configs = load_sheet_configs(task_id)
    editable_params = [ind for ind in indicators if is_editable(ind)]
    editable_params.sort(key=lambda ind: ind.get("row") or 0)
    groups = group_by_category(editable_params)
    categories = sorted(groups.keys(), key=lambda cat: min(p.get("row", 0) for p in groups[cat]))
else:
    meta = None
    editable_params = []
    groups = {}
    categories = []

# ── Layout: left = editors, right = info panel (wider for graphs) ───────────────
col_editor, col_right = st.columns([2, 2.5])

with col_editor:
    if task_id and meta:
        loaded_trial_id = st.session_state.get("loaded_trial_id")
        loaded_trial_name = st.session_state.get("loaded_trial_name", "")
        trial_loaded = st.session_state.get("_trial_loaded", False)
        param_changes = st.session_state.get("param_changes", {})
        
        # ── 状态条：显示当前模式 ──────────────────────────────────────
        if trial_loaded and not param_changes:
            st.info(f"📂 **已加载试算：{loaded_trial_name}** — 参数编辑框显示试算时的值，新修改将创建新试算")
        elif trial_loaded and param_changes:
            st.warning(f"📝 **基于试算「{loaded_trial_name}」修改** — 点击「保存并重算」将创建新试算")
        
        title_text = f"✏️ 修改参数值 — {meta.name}"
        if loaded_trial_name:
            title_text += f" | 试算: {loaded_trial_name}"
        st.title(title_text)

        hidden_set = _load_hidden_current()
        n_hidden = len(hidden_set)
        st.caption(
            f"任务ID: {task_id[:8]}...  |  可编辑参数: {len(editable_params)} 个"
            + (f"  |  已隐藏: {n_hidden} 个" if n_hidden else "")
            + (f"  |  试算数: {ts.trial_count(task_id)}" if ts.trial_count(task_id) else "")
        )

        if st.button("← 返回任务详情"):
            st.switch_page("pages/2_task_detail.py")

        st.divider()

        if not editable_params:
            st.info("参数输入表中没有找到可编辑的参数（is_input=True 且无公式）。")
            st.stop()

        # ── Snapshot banner ──────────────────────────────────────────────────
        if _has_snapshot_saved() and not st.session_state.get("_snapshot_shown", False):
            st.info("📸 已存在参数快照。点击「↩ 恢复原始值」可撤销所有修改。")
            # 使用 get_param_overrides_path 判断是否有修改，而不是设置 session_state
            # 这样避免触发额外的 rerun

        # ── Editor content ───────────────────────────────────────────────────
        if len(categories) == 1:
            _render_category(groups[categories[0]], hidden_set)
        else:
            tabs = st.tabs(categories)
            for cat, tab in zip(categories, tabs):
                with tab:
                    _render_category(groups[cat], hidden_set)
    else:
        # No task selected — show welcome message
        st.divider()
        st.markdown("""
        ### 👋 欢迎使用参数修改功能

        请在右侧面板**选择一个任务**开始。

        支持的功能：
        - 📝 **修改参数值**：编辑 Excel 参数输入表中的原始参数
        - 🌊 **影响预览**：修改参数前，预览会受影响的下游指标
        - 📊 **重算模型**：保存后自动重新计算依赖该参数的所有下游指标
        - 🕸 **影响图可视化**：以图形方式展示参数变更的传播路径
        """)
        st.divider()


with col_right:
    loaded_trial_id = st.session_state.get("loaded_trial_id")
    trial_loaded = st.session_state.get("_trial_loaded", False)
    param_changes = st.session_state.get("param_changes", {})
    
    # ── 模式判断：已加载试算（无新修改） → 试算详情面板；否则 → tabs模式 ───────────────
    # trial_loaded=True 且 param_changes={} 表示刚加载试算，没有新修改
    if trial_loaded and not param_changes:
        _render_trial_detail(loaded_trial_id)
    else:
        tab_log, tab_preview, tab_diff, tab_graph = st.tabs([
            "📝 修改日志",
            "🌊 影响预览",
            "📊 变化对比",
            "🕸 影响图",
        ])

        with tab_log:
            st.markdown("### 已修改")
            if task_id:
                if "param_changes" not in st.session_state:
                    st.session_state.param_changes = {}
                changes = st.session_state.param_changes
                trial_old_values = st.session_state.get("_trial_old_values", {})

                if changes:
                    for ind_id, new_val in changes.items():
                        ind = next((i for i in editable_params if i["id"] == ind_id), None)
                        if ind:
                            # 如果有试算旧值，使用它；否则使用指标原始值
                            if ind_id in trial_old_values:
                                old = trial_old_values[ind_id]
                            else:
                                # 从指标原始数据获取
                                vals_raw = ind.get("values_json") or []
                                if isinstance(vals_raw, str):
                                    try:
                                        vals_raw = json.loads(vals_raw)
                                    except Exception:
                                        vals_raw = []
                                old = vals_raw[0] if vals_raw else ind.get("value_year1")
                            st.markdown(f"**{ind['name']}**\n`{old}` → `{new_val}`")
                    st.divider()
                else:
                    st.caption("尚未修改任何参数")

                col_save, col_restore = st.columns(2)

                with col_save:
                    if st.button("💾 保存并重算", disabled=not changes, type="primary", key="save_recalc_btn"):
                        _do_save_and_recalculate()

                with col_restore:
                    if st.button("↩ 恢复原始值", disabled=not _has_snapshot_saved(), key="restore_btn"):
                        _do_restore_original()

                n_hidden = len(hidden_set)
                if n_hidden:
                    st.divider()
                    st.markdown(f"### 已隐藏 ({n_hidden})")
                    for ind_id in list(hidden_set):
                        ind = next((i for i in editable_params if i["id"] == ind_id), None)
                        if ind:
                            col_name, col_show = st.columns([3, 1])
                            with col_name:
                                st.caption(ind.get("name", ind_id))
                            with col_show:
                                if st.button("👁", key=f"sidebar_show_{ind_id}", help="显示"):
                                    _toggle_hidden_current(ind_id)
            else:
                st.caption("请先选择一个任务")

        with tab_preview:
            if task_id:
                _render_impact_preview()
            else:
                st.caption("请先选择一个任务")

        with tab_diff:
            if task_id:
                _render_diff_table()

                diffs = st.session_state.get("impact_diff", [])
                new_vals = st.session_state.get("_recalc_new_values", {})
                old_snap = st.session_state.get("_recalc_old_snapshot", {})

                if diffs:
                    with st.expander("🔍 调试：前 5 个变化指标", expanded=False):
                        for d in diffs[:5]:
                            ind_id = d["id"]
                            old_v = d.get("old_val")
                            new_v = d.get("new_val")
                            st.markdown(
                                f"**{d['name']}** (`{ind_id}`)\n"
                                f"- 快照旧值: `{old_v}`\n"
                                f"- 重算新值: `{new_v}`\n"
                                f"- 变化量: `{d.get('delta')}` | 变化率: `{d.get('delta_pct')}`"
                            )
                elif new_vals:
                    with st.expander("⚠️ 调试：差异为空，请检查", expanded=True):
                        st.warning("`impact_diff` 为空，但重算产生了数据。请检查差异对比逻辑。")
                        sample = list(new_vals.items())[:3]
                        for k, v in sample:
                            old = old_snap.get(k, ["无"])[0] if old_snap.get(k) else "无"
                            st.markdown(f"`{k}`: 快照=`{old}` → 重算=`{v[0] if v else '无'}`")
                        st.caption(
                            "可能原因：① Excel 重算未生效 ② 原始值与重算值相同 ③ 快照逻辑问题。"
                            " 建议检查 `src/graph/recalculator.py` 的重算逻辑。"
                        )
            else:
                st.caption("请先选择一个任务")

        with tab_graph:
            if task_id:
                html = st.session_state.get("impact_graph_html")
                if html:
                    html_full, init_error = _inject_graph_controls(html)
                    st.components.v1.html(html_full, height=700, scrolling=True)
                    if init_error:
                        st.warning(f"图形初始化问题: {init_error}。请刷新重试。")
                else:
                    st.info("💡 先修改并重算参数，即可查看影响图。")
            else:
                st.caption("请先选择一个任务")

# ── 重算进行中：轮询逻辑（暂时完全禁用）──────────────────────────────────
# 暂时禁用以测试无限刷新问题
pass
