"""战斗技能冷却、HP 护盾阴影、战斗区域裁切捕获与高危安全回归测试。"""

import gc
import os
import sys
import threading
import weakref
from types import SimpleNamespace
from unittest import mock

import cv2
import numpy as np
import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from torchlight_assistant.core.macro_engine import MacroEngine, MacroState
from torchlight_assistant.core.resource_manager import ResourceManager
from torchlight_assistant.core.skill_manager import SkillManager
from torchlight_assistant.utils.border_frame_manager import BorderFrameManager
from torchlight_assistant.utils.native_graphics_capture_manager import CaptureConfig


def _make_border_manager() -> BorderFrameManager:
    mgr = BorderFrameManager()
    mgr._frame_origin = (0, 0)
    return mgr


def _make_red_orb_frame(
    h: int = 200, w: int = 200, cx: int = 100, cy: int = 100, r: int = 50
) -> np.ndarray:
    """构造带暗红血球（类似 D4 红球）的 BGR 测试帧。"""
    frame = np.full((h, w, 3), (27, 27, 32), dtype=np.uint8)
    yy, xx = np.ogrid[:h, :w]
    orb = (xx - cx) ** 2 + (yy - cy) ** 2 <= r**2
    # 满红血 (BGR: B=4, G=2, R=90 -> HSV H=179/0, S=249, V=90)
    frame[orb] = (4, 2, 90)
    return frame


def test_hp_circle_barrier_shadow_and_gap_bridging_keep_full_hp():
    mgr = _make_border_manager()
    cx, cy, r = 100, 100, 50
    tpl_frame = _make_red_orb_frame(cx=cx, cy=cy, r=r)
    tpl_hsv = cv2.cvtColor(
        tpl_frame[cy - r : cy + r, cx - r : cx + r], cv2.COLOR_BGR2HSV
    )
    mgr.set_template_cache(
        "hp_region",
        {
            "image": tpl_hsv,
            "type": "resource_region",
            "h_tolerance": 25,
            "s_tolerance": 33,
            "v_tolerance": 67,
        },
    )

    # 模拟满血 + 下半蓝紫护盾 + 交界处 3 行紫红阴影过渡带 (H~162, S~175, V~55)
    cur = tpl_frame.copy()
    yy, xx = np.ogrid[:200, :200]
    orb = (xx - cx) ** 2 + (yy - cy) ** 2 <= r**2
    # 下半蓝紫护盾 (BGR=[81, 25, 58] -> H=134, S=176, V=81)
    cur[orb & (yy >= cy + 2)] = (81, 25, 58)
    # 交界处紫红阴影 (BGR=[35, 12, 48] -> H~161, S~191, V~48, chroma=36)
    cur[orb & (yy >= cy - 1) & (yy < cy + 2)] = (35, 12, 48)
    # 再人为放一条 2 行极暗波纹断层，验证小间隙桥接不会腰斩满血
    cur[orb & (yy >= cy - 12) & (yy < cy - 10)] = (20, 20, 22)

    hp_cfg = {
        "tolerance_h": 25,
        "tolerance_s": 33,
        "tolerance_v": 67,
        "half": "left",
        "detect_barrier": True,
    }
    pct = mgr.compare_resource_circle(cur, cx, cy, r, "hp", color_config=hp_cfg)
    assert pct is not None
    assert pct >= 95.0, f"满血半盾+阴影不应被腰斩，实际={pct:.1f}%"


def test_hp_circle_empty_glass_and_purple_tint_never_mask_low_hp():
    mgr = _make_border_manager()
    cx, cy, r = 100, 100, 50
    tpl_frame = _make_red_orb_frame(cx=cx, cy=cy, r=r)
    tpl_hsv = cv2.cvtColor(
        tpl_frame[cy - r : cy + r, cx - r : cx + r], cv2.COLOR_BGR2HSV
    )
    mgr.set_template_cache("hp_region", {"image": tpl_hsv, "type": "resource_region"})

    hp_cfg = {
        "tolerance_h": 25,
        "tolerance_s": 33,
        "tolerance_v": 67,
        "half": "left",
        "detect_barrier": True,
    }
    yy, xx = np.ogrid[:200, :200]
    orb = (xx - cx) ** 2 + (yy - cy) ** 2 <= r**2

    # 1) 暗灰空血玻璃（带微弱暗红反光）+ 底部 15% 残血 -> 必须报残血
    empty = np.full((200, 200, 3), (27, 24, 38), dtype=np.uint8)
    empty[orb & (yy >= cy + r - 15)] = (4, 2, 90)
    pct_empty = mgr.compare_resource_circle(
        empty, cx, cy, r, "hp", threshold=40.0, color_config=hp_cfg
    )
    assert pct_empty is not None and pct_empty <= 20.0

    # 2) P1 合成反例：底部 20% 红血 + 上方 80% 淡紫空玻璃 BGR=(38, 24, 44) -> 必须报约 20%，绝不越过 40%
    purple_tint = np.full((200, 200, 3), (38, 24, 44), dtype=np.uint8)
    purple_tint[orb & (yy >= cy + r - 20)] = (4, 2, 90)
    pct_tint = mgr.compare_resource_circle(
        purple_tint, cx, cy, r, "hp", threshold=40.0, color_config=hp_cfg
    )
    assert pct_tint is not None and pct_tint <= 25.0, (
        f"淡紫空玻璃反例不应把 20% 残血判高，实际={pct_tint}"
    )

    # 3) 底部 20% 红血 + 上方 80% 实心亮蓝紫护盾遮蔽底色 -> 诚实返回 None(未知)，绝不谎报 99% 满血
    full_barrier_obscured = np.full((200, 200, 3), (83, 26, 44), dtype=np.uint8)
    full_barrier_obscured[orb & (yy >= cy + r - 20)] = (4, 2, 90)
    pct_obscured = mgr.compare_resource_circle(
        full_barrier_obscured, cx, cy, r, "hp", threshold=40.0, color_config=hp_cfg
    )
    assert pct_obscured is None, f"护盾完全盖过红血液面时应返回未知 None，实际={pct_obscured}"

    # 4) 真残血 18% + 顶部外环擦到 3 行蓝边 -> 上界定理必判定 <40% 及时救命
    low_with_rim = np.full((200, 200, 3), (27, 27, 32), dtype=np.uint8)
    low_with_rim[orb & (yy <= cy - r + 4)] = (83, 26, 44)
    low_with_rim[orb & (yy >= cy + r - 18)] = (4, 2, 90)
    pct_rim = mgr.compare_resource_circle(
        low_with_rim, cx, cy, r, "hp", threshold=40.0, color_config=hp_cfg
    )
    assert pct_rim is not None and pct_rim < 40.0


def test_hp_circle_barrier_top_noise_and_internal_gaps_stay_unknown():
    """P1-1 回归：80% 蓝盾 + 20% 底红基准在盾顶加 1 行红或盾内插两条 7px 断带时均须保持未知。"""
    mgr = _make_border_manager()
    cx, cy, r = 100, 100, 64
    tpl_frame = _make_red_orb_frame(h=220, w=220, cx=cx, cy=cy, r=r)
    tpl_hsv = cv2.cvtColor(
        tpl_frame[cy - r : cy + r, cx - r : cx + r], cv2.COLOR_BGR2HSV
    )
    mgr.set_template_cache("hp_region", {"image": tpl_hsv, "type": "resource_region"})
    hp_cfg = {
        "tolerance_h": 25,
        "tolerance_s": 33,
        "tolerance_v": 67,
        "half": "left",
        "detect_barrier": True,
    }
    yy, xx = np.ogrid[:220, :220]
    orb = (xx - cx) ** 2 + (yy - cy) ** 2 <= r**2
    orb_top = cy - r
    orb_bot = cy + r
    red_start = orb_bot - 26  # 底部约 20% 可见红血

    # 基准：上方 80% 实心蓝盾 + 底部 20% 可见红血 -> None
    base = np.full((220, 220, 3), (83, 26, 44), dtype=np.uint8)
    base[orb & (yy >= red_start)] = (4, 2, 90)
    assert (
        mgr.compare_resource_circle(
            base, cx, cy, r, "hp", threshold=40.0, color_config=hp_cfg
        )
        is None
    )

    # 反例 A：仅在盾顶加入 1 行模板红色 -> 仍须返回 None，绝不跳到 99.2%
    one_row_red = base.copy()
    one_row_red[orb & (yy == orb_top + 1)] = (4, 2, 90)
    assert (
        mgr.compare_resource_circle(
            one_row_red, cx, cy, r, "hp", threshold=40.0, color_config=hp_cfg
        )
        is None
    )

    # 反例 A 变体：盾顶加入 2 行模板红色（不足 3 行连续红血）-> 仍须返回 None
    two_rows_red = base.copy()
    two_rows_red[orb & (yy >= orb_top + 1) & (yy <= orb_top + 2)] = (4, 2, 90)
    assert (
        mgr.compare_resource_circle(
            two_rows_red, cx, cy, r, "hp", threshold=40.0, color_config=hp_cfg
        )
        is None
    )

    # 反例 B：在蓝盾内部插入两条 7 像素未匹配带 -> 仍须返回 None，绝不跳到 29.7% 触发药剂
    split_barrier = base.copy()
    split_barrier[orb & (yy >= orb_top + 30) & (yy < orb_top + 37)] = (27, 27, 32)
    split_barrier[orb & (yy >= orb_top + 68) & (yy < orb_top + 75)] = (27, 27, 32)
    assert (
        mgr.compare_resource_circle(
            split_barrier, cx, cy, r, "hp", threshold=40.0, color_config=hp_cfg
        )
        is None
    )

    # 反例 C：高盾上方隔着大片空玻璃出现 3 行顶部红噪点（未与盾顶连通）-> 仍须返回 None
    floating_red = np.full((220, 220, 3), (27, 27, 32), dtype=np.uint8)
    floating_red[orb & (yy >= orb_top + 1) & (yy <= orb_top + 3)] = (4, 2, 90)
    floating_red[orb & (yy >= orb_top + 24) & (yy < red_start)] = (83, 26, 44)
    floating_red[orb & (yy >= red_start)] = (4, 2, 90)
    assert (
        mgr.compare_resource_circle(
            floating_red, cx, cy, r, "hp", threshold=40.0, color_config=hp_cfg
        )
        is None
    )

    # 正例：下方 30% 半盾托底 + 上方紧连露出 30% 真实红血（共 60% 血，顶部 40% 空玻璃）-> 精确读出 ~60%
    half_shield_known = np.full((220, 220, 3), (27, 27, 32), dtype=np.uint8)
    half_shield_known[orb & (yy >= orb_top + 51) & (yy < orb_bot - 38)] = (4, 2, 90)
    half_shield_known[orb & (yy >= orb_bot - 38)] = (83, 26, 44)
    pct_known = mgr.compare_resource_circle(
        half_shield_known, cx, cy, r, "hp", threshold=40.0, color_config=hp_cfg
    )
    assert pct_known is not None and 55.0 <= pct_known <= 65.0


def test_hp_circle_dim_barrier_brightness_boundary_stays_unknown_while_purple_empty_reports_low():
    """剩余问题回归：暗盾亮度从 BGR(48,15,26) 降 1 级到 (47,15,26) 必须同样保持未知，淡紫空玻璃仍报低。"""
    mgr = _make_border_manager()
    cx, cy, r = 100, 100, 64
    tpl_frame = _make_red_orb_frame(h=220, w=220, cx=cx, cy=cy, r=r)
    tpl_hsv = cv2.cvtColor(
        tpl_frame[cy - r : cy + r, cx - r : cx + r], cv2.COLOR_BGR2HSV
    )
    mgr.set_template_cache("hp_region", {"image": tpl_hsv, "type": "resource_region"})
    hp_cfg = {
        "tolerance_h": 25,
        "tolerance_s": 33,
        "tolerance_v": 67,
        "half": "left",
        "detect_barrier": True,
    }
    yy, xx = np.ogrid[:220, :220]
    orb = (xx - cx) ** 2 + (yy - cy) ** 2 <= r**2
    orb_top = cy - r
    orb_bot = cy + r
    red_start = orb_bot - 26  # 底部约 20% 可见红血

    def make_shield_case(mid_bgr, *, with_top_rim: bool = True):
        frame = np.full((220, 220, 3), mid_bgr, dtype=np.uint8)
        if with_top_rim:
            frame[orb & (yy < orb_top + 12)] = (83, 26, 44)  # 顶部少量亮蓝盾边
        frame[orb & (yy >= red_start)] = (4, 2, 90)  # 底部 20% 红血
        return frame

    # 1) 对照两帧：BGR=(48,15,26) 与 BGR=(47,15,26) 仅差 1 个亮度级 -> 两帧均须返回 None
    assert (
        mgr.compare_resource_circle(
            make_shield_case((48, 15, 26)), cx, cy, r, "hp", threshold=40.0, color_config=hp_cfg
        )
        is None
    )
    assert (
        mgr.compare_resource_circle(
            make_shield_case((47, 15, 26)), cx, cy, r, "hp", threshold=40.0, color_config=hp_cfg
        )
        is None
    )
    # 2) 无顶部亮蓝边的全暗盾 BGR=(47,15,26) 以及更暗临界盾 BGR=(35,12,20) -> 同样返回 None
    assert (
        mgr.compare_resource_circle(
            make_shield_case((47, 15, 26), with_top_rim=False),
            cx,
            cy,
            r,
            "hp",
            threshold=40.0,
            color_config=hp_cfg,
        )
        is None
    )
    assert (
        mgr.compare_resource_circle(
            make_shield_case((35, 12, 20)), cx, cy, r, "hp", threshold=40.0, color_config=hp_cfg
        )
        is None
    )
    # 3) 实心盾阈值本身未被放宽：BGR=(47,15,26) 不会被 _create_hp_barrier_mask 识别为实心盾
    dim_hsv = cv2.cvtColor(np.array([[[47, 15, 26]]], dtype=np.uint8), cv2.COLOR_BGR2HSV)
    assert bool(mgr._create_hp_barrier_mask(dim_hsv)[0, 0]) is False
    assert bool(mgr._create_hp_ambiguous_barrier_mask(dim_hsv)[0, 0]) is True

    # 4) 此前淡紫空玻璃 BGR=(38,24,44) + 底部 20% 红血 -> 必须继续准确报低
    pct_purple = mgr.compare_resource_circle(
        make_shield_case((38, 24, 44), with_top_rim=False),
        cx,
        cy,
        r,
        "hp",
        threshold=40.0,
        color_config=hp_cfg,
    )
    assert pct_purple is not None and pct_purple <= 25.0
    pct_purple_rim = mgr.compare_resource_circle(
        make_shield_case((38, 24, 44), with_top_rim=True),
        cx,
        cy,
        r,
        "hp",
        threshold=40.0,
        color_config=hp_cfg,
    )
    assert pct_purple_rim is not None and pct_purple_rim < 40.0


def test_hp_circle_mixed_shield_columns_and_non_empty_core_stay_unknown():
    """定版回归：亮/暗盾同行交替、球芯混入非空玻璃颜色时，都不能当成确凿空玻璃报低。"""
    mgr = _make_border_manager()
    cx, cy, r = 100, 100, 64
    tpl_frame = _make_red_orb_frame(h=220, w=220, cx=cx, cy=cy, r=r)
    tpl_hsv = cv2.cvtColor(
        tpl_frame[cy - r : cy + r, cx - r : cx + r], cv2.COLOR_BGR2HSV
    )
    mgr.set_template_cache("hp_region", {"image": tpl_hsv, "type": "resource_region"})
    hp_cfg = {
        "tolerance_h": 25,
        "tolerance_s": 33,
        "tolerance_v": 67,
        "half": "left",
        "detect_barrier": True,
    }
    yy, xx = np.ogrid[:220, :220]
    dist = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
    orb = dist <= r
    core = dist <= r * 0.78
    even_cols = (xx % 2 == 0)
    red_start = cy + r - 26  # 底部约 20% 可见红血

    def hp(frame):
        return mgr.compare_resource_circle(
            frame, cx, cy, r, "hp", threshold=40.0, color_config=hp_cfg
        )

    # 1) 亮盾(48,15,26)与暗盾(47,15,26)隔列交替，单类都不足 60%，并集覆盖整行 -> None
    alternating = np.zeros((220, 220, 3), dtype=np.uint8)
    alternating[orb & even_cols] = (48, 15, 26)
    alternating[orb & ~even_cols] = (47, 15, 26)
    alternating[orb & (yy >= red_start)] = (4, 2, 90)
    assert hp(alternating) is None

    # 2) 实心蓝盾作底，球芯隔列放亮红(0,0,200)，没有空玻璃 -> None（不能被球芯压到药线下）
    core_bright_red = np.full((220, 220, 3), (83, 26, 44), dtype=np.uint8)
    core_bright_red[core & even_cols] = (0, 0, 200)
    assert hp(core_bright_red) is None

    # 3) 整个半圆隔列亮红/实心盾：单行盾色只有 50%，仍须进入遮挡分支 -> None
    full_bright_red = np.full((220, 220, 3), (83, 26, 44), dtype=np.uint8)
    full_bright_red[orb & even_cols] = (0, 0, 200)
    assert hp(full_bright_red) is None

    # 4) 球芯一半空玻璃、一半实心盾（同行颜色混杂）-> 不是确凿空行 -> None
    mixed_empty = np.full((220, 220, 3), (83, 26, 44), dtype=np.uint8)
    mixed_empty[core & even_cols] = (27, 27, 32)
    assert hp(mixed_empty) is None

    # 5) 正向对照：顶部亮盾边 + 中段连续空玻璃 + 底部 20% 红血 -> 仍报低
    real_low = np.full((220, 220, 3), (27, 27, 32), dtype=np.uint8)
    real_low[orb & (yy < cy - r + 12)] = (83, 26, 44)
    real_low[orb & (yy >= red_start)] = (4, 2, 90)
    pct_low = hp(real_low)
    assert pct_low is not None and pct_low < 40.0


def test_hud_anchors_skip_resource_check_on_transition_and_allow_partial_occlusion():
    mgr = _make_border_manager()
    # 构造带 5 个独特纹理键标的 F8 校准帧
    f8_frame = np.full((120, 400, 4), (20, 20, 20, 255), dtype=np.uint8)
    anchors = []
    for i in range(5):
        x = 20 + i * 64
        y = 80
        anchors.append({"x": x, "y": y, "width": 18, "height": 17})
        # 灰底黑字键标纹理
        f8_frame[y : y + 17, x : x + 18, :3] = (95, 95, 95)
        f8_frame[y + 3 : y + 14, x + 5 : x + 13, :3] = (18, 18, 18)

    res_cfg = {
        "hp_config": {
            "enabled": True,
            "key": "1",
            "threshold": 40,
            "cooldown": 600,
            "detection_mode": "circle",
            "center_x": 30,
            "center_y": 30,
            "radius": 20,
        },
        "hud_anchors": anchors,
    }
    mgr.prepare_border({}, res_cfg)
    hp_region = mgr.get_resource_region_from_config(res_cfg["hp_config"])
    mgr._update_template_cache_from_frame(f8_frame, {"hp_region": hp_region})

    # 1) 正常帧 HUD 可见
    assert mgr.is_hud_visible(f8_frame) is True

    # 2) 前 4 个键标被暴击飘字遮挡，仅剩第 5 个键标可见 -> 仍判定 HUD 在场
    occluded = f8_frame.copy()
    for a in anchors[:4]:
        occluded[a["y"] : a["y"] + a["height"], a["x"] : a["x"] + a["width"], :3] = (40, 200, 240)
    assert mgr.is_hud_visible(occluded) is True

    # 3) 换层黑屏（HUD 全部消失）-> is_hud_visible 为 False，ResourceManager 直接跳过不按药剂
    black_transition = np.zeros_like(f8_frame)
    assert mgr.is_hud_visible(black_transition) is False

    pressed = []
    rm = ResourceManager(
        mgr,
        SimpleNamespace(
            execute_hp_potion=lambda k: pressed.append(k) or True,
            execute_mp_potion=lambda k: pressed.append(k) or True,
        ),
    )
    rm.update_config(res_cfg)
    rm.start()
    assert rm.check_and_execute_resources(black_transition) is False
    assert pressed == []


def test_resource_manager_single_frame_per_tick_never_bypasses_hud_gate_on_none():
    """P1-2 回归：首次取帧返回 None 后不得重取转场帧绕过 HUD 门禁，恢复正常 HUD 后仍可喝药。"""
    mgr = _make_border_manager()
    cx, cy, r = 40, 40, 20
    # 构造 F8 满血 + 5 个固定技能栏锚点
    f8_frame = np.full((120, 400, 4), (20, 20, 20, 255), dtype=np.uint8)
    yy, xx = np.ogrid[:120, :400]
    orb = (xx - cx) ** 2 + (yy - cy) ** 2 <= r**2
    f8_frame[orb, :3] = (4, 2, 90)

    anchors = []
    for i in range(5):
        ax, ay = 20 + i * 64, 85
        anchors.append({"x": ax, "y": ay, "width": 18, "height": 17})
        f8_frame[ay : ay + 17, ax : ax + 18, :3] = (95, 95, 95)
        f8_frame[ay + 3 : ay + 14, ax + 5 : ax + 13, :3] = (18, 18, 18)

    res_cfg = {
        "hp_config": {
            "enabled": True,
            "key": "1",
            "threshold": 40,
            "cooldown": 600,
            "detection_mode": "circle",
            "center_x": cx,
            "center_y": cy,
            "radius": r,
            "tolerance_h": 25,
            "tolerance_s": 33,
            "tolerance_v": 67,
            "half": "left",
        },
        "mp_config": {
            "enabled": True,
            "key": "2",
            "threshold": 30,
            "cooldown": 600,
            "detection_mode": "circle",
            "center_x": cx,
            "center_y": cy,
            "radius": r,
            "half": "right",
        },
        "hud_anchors": anchors,
    }
    mgr.prepare_border({}, res_cfg)
    hp_region = mgr.get_resource_region_from_config(res_cfg["hp_config"])
    mgr._update_template_cache_from_frame(
        f8_frame, {"hp_region": hp_region, "mp_region": hp_region}
    )

    # 转场黑屏帧（无 HUD 锚点、HP 读数 0%）
    transition_frame = np.zeros_like(f8_frame)
    # 正常 HUD + 底部 15% 残血帧（HP 应触发药键 "1"）
    low_hp_hud_frame = f8_frame.copy()
    low_hp_hud_frame[orb & (yy < cy + r - 6), :3] = (27, 27, 32)

    # 依次返回：None -> 转场帧 -> 正常 HUD 残血帧
    frame_queue = [None, transition_frame, low_hp_hud_frame]
    get_frame_calls = 0

    def fake_get_current_frame():
        nonlocal get_frame_calls
        get_frame_calls += 1
        return frame_queue.pop(0)

    mgr.get_current_frame = fake_get_current_frame

    pressed = []
    rm = ResourceManager(
        mgr,
        SimpleNamespace(
            execute_hp_potion=lambda k: pressed.append(("hp", k)) or True,
            execute_mp_potion=lambda k: pressed.append(("mp", k)) or True,
        ),
    )
    rm.update_config(res_cfg)
    rm.start()

    # 第 1 轮：拿到 None 后立即结束，绝不再重取队列里的转场帧！
    assert rm.check_and_execute_resources() is False
    assert get_frame_calls == 1
    assert pressed == []

    # 第 2 轮：拿到转场帧，HUD 不可见直接跳过，不喝药！
    assert rm.check_and_execute_resources() is False
    assert get_frame_calls == 2
    assert pressed == []

    # 第 3 轮：恢复正常 HUD 且残血，仅取 1 帧供 HP/MP 共用并正确触发 HP 药键 "1"！
    assert rm.check_and_execute_resources() is True
    assert get_frame_calls == 3
    assert ("hp", "1") in pressed

    # 直接调用 _is_resource_low(None) 时，内部取到的转场帧也受 HUD 门禁保护
    rm._flask_cooldowns.clear()
    frame_queue.append(transition_frame)
    assert rm._is_resource_low("hp", None, config=res_cfg["hp_config"]) is False


def test_hp_circle_respects_detect_barrier_false():
    mgr = _make_border_manager()
    cx, cy, r = 100, 100, 50
    tpl_frame = _make_red_orb_frame(cx=cx, cy=cy, r=r)
    tpl_hsv = cv2.cvtColor(
        tpl_frame[cy - r : cy + r, cx - r : cx + r], cv2.COLOR_BGR2HSV
    )
    mgr.set_template_cache("hp_region", {"image": tpl_hsv, "type": "resource_region"})

    # 整球覆满紫红阴影，关闭 detect_barrier 后不应被识别为填充
    cur = np.full((200, 200, 3), (35, 12, 48), dtype=np.uint8)
    pct = mgr.compare_resource_circle(
        cur,
        cx,
        cy,
        r,
        "hp",
        color_config={
            "tolerance_h": 10,
            "tolerance_s": 20,
            "tolerance_v": 20,
            "detect_barrier": False,
        },
    )
    assert pct == 0.0


def test_hp_circle_missing_or_mismatched_template_fails_closed_without_polluting_cache():
    mgr = _make_border_manager()
    frame = _make_red_orb_frame(cx=100, cy=100, r=50)

    # 1) 缺模板：必须 fail-closed 返回 None，不得把当前运行帧写入缓存污染后续检测
    assert mgr.compare_resource_circle(frame, 100, 100, 50, "hp") is None
    assert mgr.has_template_cache("hp_region") is False

    # 2) 模板尺寸不匹配（例如热改半径 50->64 未重按 F8）：返回 None 不崩
    small_tpl = np.zeros((100, 100, 3), dtype=np.uint8)
    mgr.set_template_cache("hp_region", {"image": small_tpl, "type": "resource_region"})
    big_frame = _make_red_orb_frame(h=300, w=300, cx=150, cy=150, r=64)
    assert mgr.compare_resource_circle(big_frame, 150, 150, 64, "hp") is None

    # 3) liquid_by_brightness=True 不依赖模板，在空缓存下仍可正常判定
    mgr_no_tpl = _make_border_manager()
    bright_frame = np.full((200, 200, 3), (0, 0, 200), dtype=np.uint8)
    pct = mgr_no_tpl.compare_resource_circle(
        bright_frame,
        100,
        100,
        50,
        "hp",
        color_config={"liquid_by_brightness": True, "s_min": 30, "v_min": 25},
    )
    assert pct is not None and pct >= 95.0


def test_cooldown_bgr_tolerates_scene_color_shift_and_rejects_thin_buff_digit_and_cd():
    mgr = _make_border_manager()
    # 构造 D4 暗蓝底纹 + 亮色图标纹样 15x15（旧 HSV S<=20 会因暗部微小色偏误杀）
    frame_tpl = np.zeros((60, 60, 4), dtype=np.uint8)
    patch = np.full((15, 15, 3), (52, 34, 18), dtype=np.uint8)
    patch[2:13, 2:13] = (145, 110, 45)
    frame_tpl[10:25, 10:25, :3] = patch
    frame_tpl[10:25, 10:25, 3] = 255

    mgr.skill_coords = [{"name": "Skill1_cooldown", "x": 10, "y": 10, "size": 15}]
    mgr._update_template_cache_from_frame(frame_tpl)
    assert "bgr_image" in mgr._template_cache["Skill1_cooldown"]

    # 1) 跨场景环境色偏 (+10 B, -4 G, +5 R)：显式 BGR 模式稳稳保持 100%
    shifted = frame_tpl.copy()
    shifted_bgr = np.clip(
        patch.astype(np.int16) + np.array([10, -4, 5], dtype=np.int16), 0, 255
    ).astype(np.uint8)
    shifted[10:25, 10:25, :3] = shifted_bgr
    pct_shifted = mgr.compare_cooldown_image(
        shifted, 10, 10, "Skill1", 15, detection_mode="bgr"
    )
    assert pct_shifted == 100.0

    # 2) P2 细字回归：仅把 35 个真实细亮绿像素(15.6% 面积)直接叠到干净 F8 空白底图上
    #    必须被局部剧烈突变抑制压低到远低于 80%，不得误判为无层数就绪
    thin_buff = frame_tpl.copy()
    # 35 像素细竖笔 "1" (12x2 + 11x1 = 35px / 225px = 15.6%)
    thin_buff[12:24, 15:17, :3] = (40, 235, 95)
    thin_buff[12:23, 14:15, :3] = (40, 235, 95)
    pct_thin = mgr.compare_cooldown_image(
        thin_buff, 10, 10, "Skill1", 15, detection_mode="bgr"
    )
    assert pct_thin is not None and pct_thin < 50.0, (
        f"35像素细绿字叠干净底图应被强突变抑制拒绝，实际={pct_thin}"
    )

    # 3) 冷却压暗（D4 冷却遮罩亮度降至约 35%）：必须远低于 60%
    dark_cd = frame_tpl.copy()
    dark_cd[10:25, 10:25, :3] = (patch * 0.35).astype(np.uint8)
    pct_cd = mgr.compare_cooldown_image(
        dark_cd, 10, 10, "Skill1", 15, detection_mode="bgr"
    )
    assert pct_cd is not None and pct_cd < 60.0

    # 4) 兼容旧格式（仅含 HSV "image"、不含 "bgr_image" 的缓存模板）
    hsv_only = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    mgr.set_template_cache("LegacySkill_cooldown", {"image": hsv_only})
    pct_legacy = mgr.compare_cooldown_image(
        shifted, 10, 10, "LegacySkill", 15, detection_mode="bgr"
    )
    assert pct_legacy == 100.0


def test_skill_manager_cooldown_defaults_preserve_hsv_95_and_allow_explicit_bgr():
    manager = object.__new__(SkillManager)
    manager.debug_display_manager = None
    manager._global_config = {}
    calls = []
    score = {"val": 94.0}
    manager.border_frame_manager = SimpleNamespace(
        compare_cooldown_image=lambda *args, **kwargs: calls.append(kwargs) or score["val"]
    )
    frame = np.zeros((20, 20, 4), dtype=np.uint8)
    sc = {
        "TriggerMode": 1,
        "CooldownCoordX": 1,
        "CooldownCoordY": 1,
        "CooldownSize": 12,
    }

    # 1) 默认不改变未验证配置：保持 HSV + 95.0% 阈值
    assert manager._check_cooldown_ready("Skill1", sc, frame) is False
    assert "detection_mode" not in calls[-1]
    score["val"] = 95.0
    assert manager._check_cooldown_ready("Skill1", sc, frame) is True

    # 2) 显式启用 cooldown_detection_mode="bgr"：默认阈值 80.0%，可再由 cooldown_match_threshold 覆盖
    manager._global_config = {"cooldown_detection_mode": "bgr"}
    score["val"] = 82.0
    assert manager._check_cooldown_ready("Skill1", sc, frame) is True
    assert calls[-1]["detection_mode"] == "bgr"
    score["val"] = 79.9
    assert manager._check_cooldown_ready("Skill1", sc, frame) is False

    manager._global_config = {
        "cooldown_detection_mode": "bgr",
        "cooldown_match_threshold": 75,
    }
    assert manager._check_cooldown_ready("Skill1", sc, frame) is True
    manager._global_config = {
        "cooldown_detection_mode": "bgr",
        "cooldown_match_threshold": "bad",
    }
    assert manager._check_cooldown_ready("Skill1", sc, frame) is False


def test_snapshot_origin_stays_bound_to_older_frame_after_region_moves():
    """P2-3 回归：跨过 16 帧并移动裁区后旧快照原点仍有效，且释放旧快照后不被 manager 强持有。"""
    mgr = _make_border_manager()
    mgr.running = True
    mgr.paused = False
    mgr._snapshot_reuse_window = 0.0  # 强制每次都抓新帧

    # 旧帧原点 x=100：像素值编码其真实绝对 X 坐标 (100..119)
    raw_old = np.zeros((10, 20, 4), dtype=np.uint8)
    for col in range(20):
        raw_old[:, col, 0] = 100 + col
    # 新帧原点 x=104：像素值编码其真实绝对 X 坐标 (104..123)
    raw_new = np.zeros((10, 20, 4), dtype=np.uint8)
    for col in range(20):
        raw_new[:, col, 0] = 104 + col

    frames_seq = [(raw_old, {"x": 100, "y": 0})] + [
        (raw_new, {"x": 104, "y": 0}) for _ in range(24)
    ]
    frames_iter = iter(frames_seq)
    state = {"rect": None}

    def get_latest_frame():
        f, r = next(frames_iter)
        state["rect"] = r
        return f

    mgr.graphics_capture = SimpleNamespace(
        get_latest_frame=get_latest_frame,
        get_latest_frame_rect=lambda: state["rect"],
    )

    old_snap = mgr.get_current_frame()
    assert old_snap.flags.writeable is False
    old_ref = weakref.ref(old_snap)
    region_initial = mgr.get_region_from_frame(old_snap, 106, 0, 1, 1)
    assert type(region_initial) is np.ndarray
    assert int(region_initial[0, 0, 0]) == 106

    # 连续获取 24 张新快照（远超旧 16 帧队列上限）且原点已移至 104
    for idx in range(24):
        new_snap = mgr.get_current_frame()
        assert int(mgr.get_region_from_frame(new_snap, 106, 0, 1, 1)[0, 0, 0]) == 106
        if idx in (0, 14, 15, 23):
            # 关键断言：无论经过 1、15、16 还是 24 张新帧，旧快照始终读出绝对坐标 106（不是 102！）
            assert int(mgr.get_region_from_frame(old_snap, 106, 0, 1, 1)[0, 0, 0]) == 106

    # 消费者释放旧快照后，BorderFrameManager 不得仅为保留原点而继续强持有整张图片
    del region_initial
    del old_snap
    gc.collect()
    assert old_ref() is None


def test_hot_capture_region_update_failure_triggers_stop_instead_of_running_blind():
    """P2-4 回归：裁切热更新与全屏回退双失败时同代延迟回调必须停机，换代后旧回调必须无效。"""
    from PySide6.QtCore import QTimer

    def _make_engine():
        engine = object.__new__(MacroEngine)
        engine._state = MacroState.RUNNING
        engine._prepared_mode = "combat"
        engine._transition_lock = threading.RLock()
        engine._cleanup_done = False
        engine._runtime_attempt_epoch = 1
        engine._runtime_start_epoch = 1
        engine._global_config = {}
        engine._skills_config = {}
        engine.resource_manager = SimpleNamespace(update_config=lambda *_args: None)
        engine.input_handler = SimpleNamespace(
            dry_run_mode=False,
            set_target_window=lambda *_args: True,
        )
        engine._sync_ahk_target_window = lambda *_args: True
        engine._sync_ahk_runtime_config = lambda *_args: True
        engine._update_osd_visibility = lambda: None
        engine.stop_macro = mock.Mock(return_value=True)
        engine.border_manager = SimpleNamespace(
            prepare_border=lambda *_args: None,
            get_capture_region=lambda: (500, 900, 600, 150),
            update_capture_region=lambda *_args: False,
            _template_cache={},
        )
        return engine

    # 1) 同一运行世代：执行延迟回调必须触发 stop_macro()
    same_gen_engine = _make_engine()
    scheduled_same = []
    with mock.patch.object(
        QTimer, "singleShot", side_effect=lambda delay, cb: scheduled_same.append((delay, cb))
    ):
        same_gen_engine._on_config_updated({}, {"resource_management": {}})
    assert len(scheduled_same) == 1 and scheduled_same[0][0] == 0
    scheduled_same[0][1]()
    same_gen_engine.stop_macro.assert_called_once_with()

    # 2) 旧轮失败 -> 用户停止并重新进入新一轮 READY -> 执行旧回调不得停掉新一轮！
    next_gen_engine = _make_engine()
    scheduled_stale = []
    with mock.patch.object(
        QTimer, "singleShot", side_effect=lambda delay, cb: scheduled_stale.append((delay, cb))
    ):
        next_gen_engine._on_config_updated({}, {"resource_management": {}})
    assert len(scheduled_stale) == 1

    # 模拟旧轮停机后用户重新按 F8 进入新一轮 READY（运行世代递增）
    next_gen_engine._state = MacroState.STOPPED
    next_gen_engine._runtime_attempt_epoch += 1
    next_gen_engine._begin_runtime_attempt("main")
    next_gen_engine._state = MacroState.READY

    # 旧回调此时才在事件循环中触发 -> 必须被世代门禁忽略
    scheduled_stale[0][1]()
    next_gen_engine.stop_macro.assert_not_called()
    assert next_gen_engine._state == MacroState.READY


def test_non_square_resource_region_computes_exact_border_and_capture_region():
    mgr = _make_border_manager()
    skills = {
        "Skill1": {
            "Enabled": True,
            "TriggerMode": 1,
            "CooldownCoordX": 777,
            "CooldownCoordY": 1012,
            "CooldownSize": 15,
        }
    }
    # 宽 200、高 30 的非正方形 OCR 文本框（旧逻辑用 max=200 会把高度撑到 y=1180 超屏！）
    resources = {
        "hp_config": {
            "enabled": True,
            "detection_mode": "text_ocr",
            "text_x1": 500,
            "text_y1": 980,
            "text_x2": 700,
            "text_y2": 1010,
        }
    }
    mgr.set_skill_coordinates(skills, resources)
    region = mgr.get_capture_region()
    # x: [500, 792) -> w=292; y: [980, 1027) -> h=47（绝非 200！）
    assert region == (500, 980, 292, 47)


def test_combat_mode_uses_capture_region_while_pathfinding_keeps_fullscreen():
    calls = []
    engine = object.__new__(MacroEngine)
    engine._global_config = {"capture_interval": 60}
    engine._set_boss_mode_active = lambda *_args, **_kwargs: None
    engine.skill_manager = SimpleNamespace(
        prepare_border_only=lambda: calls.append("prepare_border"),
        start=lambda: True,
        _is_running=True,
    )
    engine.pathfinding_manager = SimpleNamespace(start=lambda: None, is_running=True)
    engine.resource_manager = None
    engine.resource_scheduler = SimpleNamespace(start=lambda: True, is_running=lambda: True)
    engine.border_manager = SimpleNamespace(
        running=True,
        get_capture_region=lambda: (544, 925, 513, 128),
        start_capture_loop=lambda interval_ms, capture_region=None: calls.append(
            ("start_capture", interval_ms, capture_region)
        ),
        resume_capture=lambda: True,
    )

    engine._prepared_mode = "combat"
    engine._start_subsystems_based_on_mode()
    assert ("start_capture", 60, (544, 925, 513, 128)) in calls

    calls.clear()
    engine._prepared_mode = "pathfinding"
    engine._start_subsystems_based_on_mode()
    assert ("start_capture", 60, None) in calls


def test_start_capture_loop_falls_back_to_fullscreen_when_region_rejected():
    mgr = _make_border_manager()
    mgr._get_target_window_handle = lambda: 12345
    attempted = []

    class FakeCapture:
        def __init__(self, config: CaptureConfig):
            self.config = config
            self.cleaned = False

        def start_capture(self):
            attempted.append((self.config.enable_region, self.config.region_x, self.config.region_width))
            # 拒绝区域捕获，接受全屏回退
            return not self.config.enable_region

        def cleanup(self):
            self.cleaned = True

    with mock.patch(
        "torchlight_assistant.utils.native_graphics_capture_manager.NativeGraphicsCaptureManager",
        FakeCapture,
    ):
        mgr.start_capture_loop(interval_ms=60, capture_region=(-5, 925, 513, 128))

    assert mgr.running is True
    assert attempted == [(True, -5, 513), (False, 0, 0)]
    assert mgr._capture_config.enable_region is False


def test_update_capture_region_refreshes_live_session_and_falls_back_on_error():
    mgr = _make_border_manager()
    mgr.running = True
    mgr._capture_config = CaptureConfig(
        enable_region=True, region_x=544, region_y=925, region_width=513, region_height=128
    )
    mgr._frame_snapshot = np.zeros((10, 10, 4), dtype=np.uint8)
    sent = []

    def fake_set_config(cfg):
        sent.append(cfg)
        if cfg.get("enable_region") and cfg["region"]["x"] < -9999:
            return False
        return True

    mgr.graphics_capture = SimpleNamespace(set_capture_config=fake_set_config)

    # 1) 相同区域不重复下发
    assert mgr.update_capture_region((544, 925, 513, 128)) is True
    assert sent == []

    # 2) 新区域合法 -> 更新原生会话并作废旧快照
    assert mgr.update_capture_region((500, 900, 600, 150)) is True
    assert sent[-1]["enable_region"] is True
    assert sent[-1]["region"] == {"x": 500, "y": 900, "width": 600, "height": 150}
    assert mgr._frame_snapshot is None

    # 3) 新区域被原生层拒绝 -> 自动回退全屏
    assert mgr.update_capture_region((-10000, 0, 500, 500)) is True
    assert sent[-1] == {"enable_region": False}
    assert mgr._capture_config.enable_region is False


def test_ready_disables_debug_save_by_default_and_save_error_does_not_raise_typeerror():
    mgr = _make_border_manager()
    mgr.enable_debug_save()
    frame = np.zeros((10, 10, 4), dtype=np.uint8)
    with mock.patch("os.makedirs", side_effect=OSError("disk unavailable")):
        # 修复前会因 LOG_ERROR(..., exc_info=True) 直接抛 TypeError
        mgr._save_debug_frame(frame)

    actions = []
    engine = object.__new__(MacroEngine)
    engine._is_debug_mode_active = False
    engine._global_config = {}
    engine._arm_main_mode = lambda _ctx: True
    engine._sync_ahk_send_mode = lambda: True
    engine._prepare_target_window_for_ready = lambda: True
    engine._register_secondary_hotkeys = lambda: True
    engine.input_handler = SimpleNamespace(start=lambda: None)
    engine.skill_manager = SimpleNamespace(prepare_border_only=lambda: None)
    engine.border_manager = SimpleNamespace(
        enable_debug_save=lambda: actions.append("enable"),
        disable_debug_save=lambda: actions.append("disable"),
        capture_once_for_debug_and_cache=lambda *args: object(),
    )
    engine.resource_manager = None
    engine._collect_resource_regions = lambda: {}
    engine._capture_interval_ms = lambda: 40
    engine._open_runtime_gate = lambda _ctx: True

    assert engine._on_state_enter(MacroState.READY) is True
    assert actions == ["disable"]


def test_ready_resyncs_ahk_runtime_config_and_rejects_sync_failure():
    synced = []
    engine = object.__new__(MacroEngine)
    engine._is_debug_mode_active = False
    engine._global_config = {
        "stationary_mode_config": {
            "force_move_hotkey": "a",
            "force_move_replacement_key": "f",
            "force_move_passthrough_keys": ["RButton"],
            "mode_type": "shift_modifier",
        },
        "resource_management": {
            "hp_config": {"enabled": True, "key": "1"},
            "mp_config": {"enabled": False, "key": "2"},
        },
    }
    engine._arm_main_mode = lambda _ctx: True
    engine._sync_ahk_send_mode = lambda: True
    engine._prepare_target_window_for_ready = lambda: True
    engine._register_secondary_hotkeys = lambda: True
    engine.skill_manager = SimpleNamespace(prepare_border_only=lambda: None)
    engine.border_manager = SimpleNamespace(
        enable_debug_save=lambda: None,
        disable_debug_save=lambda: None,
        capture_once_for_debug_and_cache=lambda *args: object(),
    )
    engine.resource_manager = None
    engine._collect_resource_regions = lambda: {}
    engine._capture_interval_ms = lambda: 40
    engine._open_runtime_gate = mock.Mock(return_value=True)

    # 批量配置同步失败时，READY 必须拒绝继续与开闸
    engine.input_handler = SimpleNamespace(
        set_force_move_key=lambda k: synced.append(("fm", k)) or True,
        set_force_move_replacement_key=lambda k: synced.append(("rep", k)) or True,
        set_force_move_passthrough_keys=lambda ks: synced.append(("pt", ks)) or True,
        batch_update_config=lambda cfg: synced.append(("batch", cfg)) or False,
        start=lambda: None,
    )
    with pytest.raises(RuntimeError, match="AHK 运行时配置同步失败"):
        engine._on_state_enter(MacroState.READY)
    engine._open_runtime_gate.assert_not_called()
    assert ("fm", "a") in synced
    assert any(item[0] == "batch" and item[1]["hp_key"] == "1" for item in synced)
