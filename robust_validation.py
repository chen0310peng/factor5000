# -*- coding: utf-8 -*-
"""无泄漏滚动验证与因子族去重工具。

本模块只做研究筛选，不读取也不修改生产因子池。最终 25% 数据是永久只读
测试集：不得用于方向、权重、入池门槛、OKX 审核或因子族代表选择。
"""
import math
import re


DIRECTION_CATS = {"波段", "日内", "超短线"}


def walk_forward_slices(n, horizon, min_train=60, min_validation=30):
    """返回三个扩张训练窗口及最终只读测试窗口。

    每个训练终点与验证起点之间留 horizon 根 embargo；验证终点也预留
    horizon 根，确保 forward return 不跨入下一段。最终测试从 75% 开始，
    最后一个验证段在 75%-horizon 处结束，二者不会交叉。
    """
    n, horizon = int(n), int(horizon)
    if n < 240 or horizon < 1:
        return None
    test_start = int(n * 0.75)
    folds = []
    for train_frac, val_frac in ((0.35, 0.50), (0.50, 0.65), (0.65, 0.75)):
        boundary = int(n * train_frac)
        raw_val_end = int(n * val_frac)
        train_end = boundary - horizon
        val_start = boundary
        val_end = raw_val_end - horizon
        if (train_end < min_train or val_end - val_start < min_validation
                or train_end >= val_start or val_start >= val_end):
            return None
        folds.append({
            "train_start": 0,
            "train_end": train_end,
            "val_start": val_start,
            "val_end": val_end,
            "train_embargo_start": train_end,
            "train_embargo_end": val_start,
            "val_embargo_start": val_end,
            "val_embargo_end": raw_val_end,
        })
    if folds[-1]["val_end"] > test_start or test_start >= n:
        return None
    return {"folds": folds, "test_start": test_start, "test_end": n,
            "horizon": horizon}


def family_of(name):
    """沿用现有归族规则：名称遇到首个含数字的 token 即截断。"""
    tokens = str(name).split("_")
    keep = []
    for token in tokens:
        if re.search(r"\d", token):
            break
        keep.append(token)
    return "_".join(keep) or str(name)


def _finite_positive(value):
    return isinstance(value, (int, float)) and math.isfinite(value) and value > 0


def valid_validation_result(result):
    """仅根据验证字段判断可否入池；刻意不读取任何 test* 字段。"""
    if not _finite_positive(result.get("w")):
        return False
    if result.get("okx_ok") is False:
        return False
    direction = result.get("dir")
    if direction not in (-1, 1):
        return False
    if not _finite_positive((result.get("icV") or 0) * direction):
        return False
    cat = result.get("cat")
    if cat in DIRECTION_CATS:
        return (_finite_positive(result.get("sharpeV"))
                and _finite_positive(result.get("pnlV")))
    if cat == "超跌超涨防护":
        hit = result.get("hitV")
        return isinstance(hit, (int, float)) and math.isfinite(hit) and hit >= 0.52
    if cat == "消息面防护":
        lift = result.get("liftV")
        return isinstance(lift, (int, float)) and math.isfinite(lift) and lift >= 1.0
    return False


def select_family_representatives(results, cat, max_count=100):
    """按验证权重排序，每族只留一个；不足 max_count 时绝不回补。"""
    pool = [r for r in results if r.get("cat") == cat and valid_validation_result(r)]
    pool.sort(key=lambda r: (-float(r["w"]), str(r.get("id", ""))))
    picked, families = [], set()
    for result in pool:
        family = family_of(result.get("name", ""))
        if family in families:
            continue
        picked.append(result)
        families.add(family)
        if len(picked) >= max_count:
            break
    return picked
