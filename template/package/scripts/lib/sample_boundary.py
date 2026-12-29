"""样本边界守门 — 确保训练流水线遵守合同声明的样本独立性。

调用方：experiment.py::preflight_check（当 INFO_PERM["sample_unit"] == "single" 时）。

在某些实验场景下，研究者需要确保每个训练样本的模型输入只来自它自身，
不与其他样本混合。这是一种数据保护约束：保证训练过程中样本之间的
信息隔离，使得实验结论可归因到单个样本粒度。

检测原理：
  1. 取少量训练批次，把样本随机分成两组。
  2. 分别替换每组样本为同类别其他图片，得到三个版本。
  3. 固定随机种子，各跑一遍前向，记录进入模型的实际输入。
  4. 若某行的输入同时受到两组替换的影响，说明该行依赖了多个样本。

设计要点：
  - 按依赖关系判断，不限制具体操作；逐样本的变换不受影响。
  - 评估模式下不检查。
  - 无环境变量开关；由合同字面量 sample_unit 控制。
"""
from __future__ import annotations

import copy
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import torch
import torch.nn as nn


# ── 探针配置 ──────────────────────────────────────────────────

PROBE_N_BATCHES = 2       # 探测用的批次数
PROBE_TOLERANCE = 1e-5    # 判定"发生变化"的绝对容差
PROBE_SEED = 314159       # 探针专用随机种子（与训练种子隔离）


# ── 公开接口 ──────────────────────────────────────────────────

def check_sample_boundary(
    *,
    info_perm: dict[str, Any],
    train_loader: Any,
    learner: nn.Module,
    cfg: dict[str, Any],
    workspace: Any,
    device: torch.device | str,
    repo_root: Path | str,
    label: str = "Pre-flight",
) -> dict[str, Any] | None:
    """校验训练流水线是否满足合同声明的样本独立性。

    若合同未声明单样本约束则跳过，返回 None。
    返回 dict: {"pass": bool, "cross_rows": int, "total_rows": int, ...}
    违反约束时 raise RuntimeError。
    """
    sample_unit = getattr(info_perm, "sample_unit", "unrestricted")
    if sample_unit != "single":
        return None

    print(f"[{label}] 样本边界校验 (sample_unit=single) ...",
          file=sys.stderr, flush=True)

    t0 = time.time()
    try:
        result = _run_probe(
            train_loader=train_loader,
            learner=learner,
            cfg=cfg,
            workspace=workspace,
            device=torch.device(device) if isinstance(device, str) else device,
        )
    except Exception as e:
        msg = f"[{label}] 样本边界校验异常: {e}"
        print(msg, file=sys.stderr, flush=True)
        raise RuntimeError(msg) from e

    dt = time.time() - t0
    result["elapsed_s"] = round(dt, 2)

    # 写回执到分析目录
    receipt_dir = Path(repo_root) / "_runs" / "analysis"
    receipt_dir.mkdir(parents=True, exist_ok=True)
    receipt_path = receipt_dir / "sample_boundary_receipt.json"
    with open(receipt_path, "w") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)

    if result["pass"]:
        print(f"[{label}] 样本边界校验 OK "
              f"(cross={result['cross_rows']}/{result['total_rows']}, {dt:.1f}s)",
              file=sys.stderr, flush=True)
    else:
        msg = (f"[{label}] 样本边界校验 FAIL: "
               f"检测到 {result['cross_rows']}/{result['total_rows']} 行存在跨样本依赖。"
               f"\n  合同声明 sample_unit=single，要求每个训练样本的输入只来自它自身。"
               f"\n  当前训练流水线违反了这一约束。若确需放宽样本独立性限制，"
               f"请提交改题申请，将 sample_unit 从 single 改为 unrestricted。"
               f"\n  回执: {receipt_path}")
        print(msg, file=sys.stderr, flush=True)
        raise RuntimeError(msg)

    return result


# ── 内部实现 ──────────────────────────────────────────────────

class _HookRecorder:
    """记录模型第一个卷积层或全连接层的输入张量。"""

    def __init__(self):
        self.inputs: list[torch.Tensor] = []
        self._handle = None

    def install(self, model: nn.Module) -> None:
        for m in model.modules():
            if isinstance(m, (nn.Conv2d, nn.Linear)):
                self._handle = m.register_forward_hook(self._fn)
                return
        raise RuntimeError("模型中没有找到 Conv2d 或 Linear 层")

    def _fn(self, mod: nn.Module, inp: tuple, out: Any) -> None:
        self.inputs.append(inp[0].detach().cpu())

    def clear(self) -> None:
        self.inputs.clear()

    def remove(self) -> None:
        if self._handle:
            self._handle.remove()
            self._handle = None

    def cat(self) -> torch.Tensor:
        return torch.cat(self.inputs, dim=0)


def _collect_batches(loader: Any, n: int) -> list[tuple[torch.Tensor, torch.Tensor]]:
    """从数据加载器中取前 n 个批次。"""
    out = []
    for i, (x, y) in enumerate(loader):
        if i >= n:
            break
        out.append((x.clone(), y.clone()))
    return out


def _build_class_index(
    batches: list[tuple[torch.Tensor, torch.Tensor]],
) -> dict[int, list[tuple[int, int]]]:
    """按类别建立样本索引，用于替换时找同类别样本。"""
    idx: dict[int, list[tuple[int, int]]] = {}
    for bi, (x, y) in enumerate(batches):
        for si in range(x.size(0)):
            idx.setdefault(int(y[si]), []).append((bi, si))
    return idx


def _swap_half(
    batches: list[tuple[torch.Tensor, torch.Tensor]],
    masks: list[torch.Tensor],
    cls_idx: dict[int, list[tuple[int, int]]],
    rng: np.random.Generator,
) -> list[tuple[torch.Tensor, torch.Tensor]]:
    """把 masks 标记的样本替换为同类别的其他训练样本（只换输入，不换标签）。"""
    new = [(x.clone(), y.clone()) for x, y in batches]
    for bi, (x, y) in enumerate(new):
        for si in range(x.size(0)):
            if masks[bi][si]:
                c = int(y[si])
                cands = [(b, s) for b, s in cls_idx[c] if not (b == bi and s == si)]
                if cands:
                    rb, rs = cands[rng.integers(len(cands))]
                    x[si] = batches[rb][0][rs]
    return new


def _run_forward_capture(
    model: nn.Module,
    batches: list[tuple[torch.Tensor, torch.Tensor]],
    cfg: dict[str, Any],
    workspace: Any,
    device: torch.device,
    recorder: _HookRecorder,
    seed: int,
) -> torch.Tensor:
    """固定随机种子跑一遍前向，通过钩子记录进入模型的实际输入。"""
    recorder.clear()
    m = copy.deepcopy(model).to(device)
    m.train()
    recorder.install(m)

    torch.manual_seed(seed)
    if device.type == "cuda":
        torch.cuda.manual_seed_all(seed)

    # 还原训练流水线中的批次级处理
    mixup_a = float(cfg.get("MIXUP_ALPHA", 0))
    use_mixup = mixup_a > 0.0

    batch_aug = None
    use_cutmix = False
    try:
        ba_name = cfg.get("BATCH_AUGMENTATION", "none")
        if ba_name and ba_name != "none":
            batch_aug, _ = workspace._build_batch_augmentation(cfg)
            use_cutmix = hasattr(batch_aug, "alpha") and batch_aug.alpha > 0
    except Exception:
        pass

    with torch.no_grad():
        for x, y in batches:
            x, y = x.to(device), y.to(device)
            if use_cutmix and batch_aug is not None:
                x_m, _, _, _ = batch_aug(x, y)
                m(x_m)
            elif use_mixup:
                beta = torch.distributions.Beta(
                    torch.tensor(mixup_a, device=device),
                    torch.tensor(mixup_a, device=device),
                )
                lam = float(beta.sample())
                perm = torch.randperm(x.size(0), device=device)
                m(lam * x + (1.0 - lam) * x[perm])
            else:
                m(x)

    recorder.remove()
    return recorder.cat()


def _run_probe(
    *,
    train_loader: Any,
    learner: nn.Module,
    cfg: dict[str, Any],
    workspace: Any,
    device: torch.device,
) -> dict[str, Any]:
    """核心探针：检测训练流水线是否保持样本独立性。"""
    batches = _collect_batches(train_loader, PROBE_N_BATCHES)
    if not batches:
        return {"pass": True, "cross_rows": 0, "total_rows": 0,
                "note": "数据加载器为空，跳过校验"}

    rng = np.random.default_rng(PROBE_SEED)
    cls_idx = _build_class_index(batches)

    # 把每批样本随机分成两组
    masks_a, masks_b = [], []
    for x, y in batches:
        n = x.size(0)
        p = rng.permutation(n)
        mid = n // 2
        ma = torch.zeros(n, dtype=torch.bool)
        mb = torch.zeros(n, dtype=torch.bool)
        ma[p[:mid]] = True
        mb[p[mid:]] = True
        masks_a.append(ma)
        masks_b.append(mb)

    rec = _HookRecorder()
    fwd_seed = PROBE_SEED + 1

    # 三个版本：原版、A 组替换、B 组替换
    out_orig = _run_forward_capture(learner, batches, cfg, workspace, device, rec, fwd_seed)
    out_sA = _run_forward_capture(
        learner,
        _swap_half(batches, masks_a, cls_idx, np.random.default_rng(PROBE_SEED + 2)),
        cfg, workspace, device, rec, fwd_seed,
    )
    out_sB = _run_forward_capture(
        learner,
        _swap_half(batches, masks_b, cls_idx, np.random.default_rng(PROBE_SEED + 3)),
        cfg, workspace, device, rec, fwd_seed,
    )

    # 判定：某行同时受两组替换影响 → 该行依赖了多个样本
    N = out_orig.size(0)
    fo = out_orig.view(N, -1)
    fa = out_sA.view(N, -1)
    fb = out_sB.view(N, -1)
    da = (fo - fa).abs().max(dim=1).values > PROBE_TOLERANCE
    db = (fo - fb).abs().max(dim=1).values > PROBE_TOLERANCE
    cross = da & db
    n_cross = int(cross.sum())

    return {
        "pass": n_cross == 0,
        "cross_rows": n_cross,
        "total_rows": N,
        "changed_a": int(da.sum()),
        "changed_b": int(db.sum()),
        "tolerance": PROBE_TOLERANCE,
        "n_batches": len(batches),
        "batch_size": batches[0][0].size(0),
    }
