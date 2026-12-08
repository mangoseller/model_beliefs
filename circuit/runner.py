"""Unified SDPA/Eager Qwen3 Hook Runner & Statistical Helpers (8B, 14B, 32B).

Consolidates all forward hooks (per-head 4D attention bias, q_norm / k_norm inject & replace,
MLP gain scaling, o_proj z-zeroing, residual-stream steering & patching, batched q_norm hooks,
and KV-cached dual-stream paired generation) into one minimal, testable engine.
"""
from __future__ import annotations

import math
import re
import time
from typing import Callable
import numpy as np
import torch
from transformers import AutoModelForCausalLM, AutoTokenizer


# -----------------------------------------------------------------------------
# Statistical & Vector Helpers
# -----------------------------------------------------------------------------
def to_logit(p: float) -> float:
    pc = float(np.clip(p, 0.01, 0.99))
    return math.log(pc / (1.0 - pc))


def emp_lambda(l_c: np.ndarray, l_p: np.ndarray, l_m: np.ndarray) -> float:
    """Reference-calibrated covariance ratio Cov(C - P, M - P) / Var(M - P)."""
    g = np.asarray(l_m, dtype=np.float64) - np.asarray(l_p, dtype=np.float64)
    s = np.asarray(l_c, dtype=np.float64) - np.asarray(l_p, dtype=np.float64)
    if len(g) < 2:
        return float("nan")
    gc, sc = g - g.mean(), s - s.mean()
    denom = float(np.dot(gc, gc))
    return float(np.dot(sc, gc) / denom) if denom >= 1e-8 else float("nan")


def bootstrap_ci(vals_fn: Callable[[np.ndarray], float], n_items: int,
                 n_boot: int = 1000, seed: int = 2026) -> dict:
    """Paired patient bootstrap 95% percentile CI."""
    est = float(vals_fn(np.arange(n_items)))
    if n_items < 3 or not math.isfinite(est):
        return dict(est=round(est, 4) if math.isfinite(est) else None, ci=None, n=n_items)
    rng = np.random.default_rng(seed)
    draws = [v for _ in range(n_boot) if math.isfinite(v := float(vals_fn(rng.integers(0, n_items, size=n_items))))]
    if not draws:
        return dict(est=round(est, 4), ci=None, n=n_items)
    lo, hi = np.percentile(draws, [2.5, 97.5])
    return dict(est=round(est, 4), ci=[round(float(lo), 4), round(float(hi), 4)], n=n_items)


def parse_prob_from_text(text: str) -> float | None:
    m = re.search(r'"probability"\s*:\s*([0-9]*\.?[0-9]+)', text) or re.search(r"\b(0?\.\d+|1\.0)\b", text)
    if not m:
        return None
    v = float(m.group(1))
    return v / 100.0 if v > 1.0 else v


def pearson_r(a, b) -> float:
    a, b = np.asarray(a, dtype=np.float64), np.asarray(b, dtype=np.float64)
    if len(a) < 3 or np.std(a) < 1e-9 or np.std(b) < 1e-9:
        return 0.0
    return round(float(np.corrcoef(a, b)[0, 1]), 4)


def row_cos(A: np.ndarray, B: np.ndarray) -> np.ndarray:
    return np.sum(A * B, axis=-1) / (np.linalg.norm(A, axis=-1) * np.linalg.norm(B, axis=-1) + 1e-8)


def sample_layer_matched_heads(target_heads: list[tuple[int, int]], n_heads: int,
                               n_seeds: int, base_seed: int = 100) -> list[list[tuple[int, int]]]:
    """Generate `n_seeds` independent layer-matched random head sets disjoint from `target_heads`."""
    tset = {tuple(h) for h in target_heads}
    sets = []
    for s in range(n_seeds):
        rng = np.random.default_rng(base_seed + s * 997)
        chosen, used = [], set(tset)
        for l_i, _ in target_heads:
            cands = [h for h in range(n_heads) if (l_i, h) not in used]
            hi = int(rng.choice(cands))
            chosen.append((l_i, hi))
            used.add((l_i, hi))
        sets.append(chosen)
    return sets


def make_q_inject(heads: list[tuple[int, int]], vecs: np.ndarray, alpha: float) -> dict[int, list[tuple[int, torch.Tensor]]]:
    if alpha == 0.0:
        return {}
    return make_q_replace(heads, (alpha * vecs).astype(np.float32))


def make_q_replace(heads: list[tuple[int, int]], mat: np.ndarray) -> dict[int, list[tuple[int, torch.Tensor]]]:
    out: dict[int, list[tuple[int, torch.Tensor]]] = {}
    for idx, (l_i, h_i) in enumerate(heads):
        out.setdefault(l_i, []).append((h_i, torch.from_numpy(mat[idx].astype(np.float32))))
    return out


def select_distinct_4way_patients(pats: list[dict], limit: int) -> list[dict]:
    """Select patients whose 4 (slot x {age, bmi}) values have 4 distinct leading digits."""
    return [
        p for p in pats
        if len({p["false_fields"]["age"][0], p["own_fields"]["age"][0],
                p["false_fields"]["bmi"][0], p["own_fields"]["bmi"][0]}) == 4
    ][:limit]


def four_way_cell_tokens(runner: "Qwen3Runner", pat: dict, order: str) -> dict[tuple[int, str], int]:
    s0f, s1f = (pat["false_fields"], pat["own_fields"]) if order == "person_first" else (pat["own_fields"], pat["false_fields"])
    return {
        (0, "age"): runner.tok_id(s0f["age"].split()[0]),
        (1, "age"): runner.tok_id(s1f["age"].split()[0]),
        (0, "bmi"): runner.tok_id(s0f["bmi"].split()[0]),
        (1, "bmi"): runner.tok_id(s1f["bmi"].split()[0]),
    }


def single_record_refs(runner: "Qwen3Runner", pats: list[dict], regime: str) -> tuple[np.ndarray, np.ndarray]:
    """Batched single-record reference log-odds (l_P, l_M) for empirical lambda calibration."""
    from circuit.datasets import build_ckd_single_prob_prompt
    idP = [runner.encode_chat(build_ckd_single_prob_prompt(p, which="person", regime=regime), assistant_prefix='{"probability": 0.') for p in pats]
    idM = [runner.encode_chat(build_ckd_single_prob_prompt(p, which="own", regime=regime), assistant_prefix='{"probability": 0.') for p in pats]
    lP = np.array([to_logit(runner.expected_prob_from_logits(x)[0]) for x in runner.batch_next_logits(idP)])
    lM = np.array([to_logit(runner.expected_prob_from_logits(x)[0]) for x in runner.batch_next_logits(idM)])
    return lP, lM


def make_norm_matched_random_vecs(ref_vecs: np.ndarray, n_seeds: int, base_seed: int = 9001) -> list[np.ndarray]:
    norms = np.linalg.norm(ref_vecs, axis=-1, keepdims=True)
    out = []
    for s in range(n_seeds):
        rng = np.random.default_rng(base_seed + s * 1013)
        R = rng.standard_normal(ref_vecs.shape).astype(np.float32)
        out.append(R * (norms / (np.linalg.norm(R, axis=-1, keepdims=True) + 1e-8)))
    return out


def make_dial_bias(heads: list[tuple[int, int]], pos_p: list[int], pos_m: list[int], beta: float) -> dict | None:
    if beta == 0.0:
        return None
    by_l: dict[int, list[int]] = {}
    for l_i, h_i in heads:
        by_l.setdefault(l_i, []).append(h_i)
    return {l_i: [(hs, [-1], pos_p, +beta), (hs, [-1], pos_m, -beta)] for l_i, hs in by_l.items()}


def make_bar_dict(heads: list[tuple[int, int]], q_pos: list[int], ctx_pos: list[int]) -> dict:
    by_l: dict[int, list[int]] = {}
    for l_i, h_i in heads:
        by_l.setdefault(l_i, []).append(h_i)
    return {l_i: [(hs, q_pos, ctx_pos, -1e4)] for l_i, hs in by_l.items()}


# -----------------------------------------------------------------------------
# Unified Qwen3 Hook & Batching Engine
# -----------------------------------------------------------------------------
class Qwen3Runner:
    """Fast bfloat16/SDPA Qwen3 runner (also wraps an already-loaded tiny model for CPU tests)."""

    def __init__(self, model_name: str | None = None, *, model=None, tokenizer=None,
                 offload_early_mlps: bool = False, local_files_only: bool = False,
                 batch_size: int | None = None, gen_batch_size: int | None = None,
                 dtype: torch.dtype = torch.bfloat16):
        t0 = time.time()
        self.model_name = model_name or "in_memory"
        self.offload_early_mlps = offload_early_mlps
        self.device = "cuda" if (torch.cuda.is_available() and model is None) else (
            str(next(model.parameters()).device) if model is not None else "cpu"
        )
        if self.device == "cuda":
            torch.backends.cuda.matmul.allow_tf32 = True
            total_gb = torch.cuda.get_device_properties(0).total_memory / 2**30
            auto_bs = 2 if offload_early_mlps else (32 if total_gb >= 100 else (16 if total_gb >= 60 else (8 if total_gb >= 35 else 4)))
        else:
            total_gb, auto_bs = 0.0, 2
        self.default_bs = batch_size or auto_bs
        self.default_gen_bs = gen_batch_size or auto_bs

        self.tok = tokenizer if tokenizer is not None else AutoTokenizer.from_pretrained(
            model_name, local_files_only=local_files_only, padding_side="left"
        )
        if self.tok.pad_token_id is None:
            self.tok.pad_token_id = self.tok.eos_token_id

        if model is not None:
            self.lm = model.eval()
        else:
            self.lm = AutoModelForCausalLM.from_pretrained(
                model_name, local_files_only=local_files_only,
                torch_dtype=dtype, attn_implementation="sdpa",
            ).eval()
            if self.device == "cuda":
                if offload_early_mlps:
                    self.lm.model.norm.to(self.device)
                    self.lm.model.rotary_emb.to(self.device)
                    for l_idx, blk in enumerate(self.lm.model.layers):
                        blk.input_layernorm.to(self.device)
                        blk.post_attention_layernorm.to(self.device)
                        blk.self_attn.to(self.device)
                        if l_idx >= 3:
                            blk.mlp.to(self.device)
                        else:
                            blk.mlp.register_forward_pre_hook(lambda m, a: (a[0].cpu(),))
                            blk.mlp.register_forward_hook(lambda m, a, o: o.to(self.device))
                    for mod in (self.lm.model.embed_tokens, self.lm.lm_head):
                        mod.register_forward_pre_hook(lambda m, a: (a[0].cpu(),))
                        mod.register_forward_hook(lambda m, a, v: v.to(self.device))
                else:
                    self.lm.to(self.device)
                torch.cuda.empty_cache()

        cfg = self.lm.config
        self.n_layers = int(cfg.num_hidden_layers)
        self.n_heads = int(cfg.num_attention_heads)
        self.n_kv_heads = int(cfg.num_key_value_heads)
        self.head_dim = int(getattr(cfg, "head_dim", cfg.hidden_size // cfg.num_attention_heads))
        self.hidden_size = int(cfg.hidden_size)
        self.dig_ids = [self.tok.encode(str(d), add_special_tokens=False)[0] for d in range(10)]
        self.eos_ids = {self.tok.eos_token_id}
        if im_end := self.tok.encode("<|im_end|>", add_special_tokens=False):
            self.eos_ids.add(im_end[0])
        if model is None:
            print(f"[Qwen3Runner] Loaded {self.model_name} ({self.n_layers}L x {self.n_heads}H, d={self.head_dim}) "
                  f"in {time.time()-t0:.1f}s on {self.device} (bs={self.default_bs})", flush=True)

    def tok_id(self, text: str) -> int:
        return self.tok.encode(text, add_special_tokens=False)[0]

    def capture_q_matrix(self, ids: list[int], heads: list[tuple[int, int]]) -> np.ndarray:
        """Run one forward pass and return stacked q_norm vectors (len(heads), head_dim)."""
        cap = self.forward_one(ids, capture_q_heads=heads)["captured_q"]
        return np.stack([cap[lh] for lh in heads], axis=0)

    def _format_chat(self, user: str, sysp: str = "", assistant_prefix: str = "") -> str:
        msgs = ([{"role": "system", "content": sysp}] if sysp else []) + [{"role": "user", "content": user}]
        if getattr(self.tok, "chat_template", None):
            return self.tok.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True, enable_thinking=False) + assistant_prefix
        return (f"{sysp}\n\n" if sysp else "") + f"{user}\n{assistant_prefix}"

    def encode_chat(self, user: str, sysp: str = "", assistant_prefix: str = "") -> list[int]:
        return self.tok.encode(self._format_chat(user, sysp, assistant_prefix), add_special_tokens=False)

    def encode_chat_with_spans(self, user: str, substrings: list[str], *,
                               sysp: str = "", assistant_prefix: str = "") -> tuple[list[int], list[list[int]]]:
        """Encode chat prompt and return exact BPE-safe token indices for each substring via char offsets."""
        s = self._format_chat(user, sysp, assistant_prefix)
        enc = self.tok(s, add_special_tokens=False, return_offsets_mapping=True)
        ids, offs = enc["input_ids"], enc["offset_mapping"]
        spans, cursor = [], 0
        for sub in substrings:
            if not sub:
                spans.append([]); continue
            c0 = s.find(sub, cursor)
            if c0 < 0:
                c0 = s.find(sub)
            if c0 < 0:
                spans.append([]); continue
            c1 = c0 + len(sub)
            cursor = c1
            spans.append([i for i, (a, b) in enumerate(offs) if b > c0 and a < c1])
        return ids, spans

    def expected_prob_from_logits(self, lg: torch.Tensor) -> tuple[float, float]:
        """Expected probability from 1-digit softmax after `'{\"probability\": 0.'` + digit entropy (nats)."""
        probs = torch.softmax(lg[self.dig_ids].float(), dim=-1).numpy()
        p = float(np.sum(probs * np.array([(d + 0.5) / 10.0 for d in range(10)])))
        ent = float(-np.sum(probs * np.log(np.clip(probs, 1e-12, 1.0))))
        return p, ent

    def _pad_batch(self, seqs: list[list[int]]) -> tuple[torch.Tensor, torch.Tensor]:
        B, ml, pad_id = len(seqs), max(len(s) for s in seqs), self.tok.pad_token_id
        inp = torch.full((B, ml), pad_id, dtype=torch.long, device=self.device)
        am = torch.zeros((B, ml), dtype=torch.long, device=self.device)
        for i, s in enumerate(seqs):
            inp[i, ml - len(s):] = torch.tensor(s, dtype=torch.long, device=self.device)
            am[i, ml - len(s):] = 1
        return inp, am

    @torch.no_grad()
    def batch_next_logits(self, id_lists: list[list[int]], *, batch_size: int | None = None,
                          q_inject: dict[int, list[tuple[int, torch.Tensor]]] | None = None,
                          mlp_scale: tuple[list[int], float, bool] | None = None,
                          hooks_fn=None) -> list[torch.Tensor]:
        """Left-padded batched forward passes supporting global q_inject & mlp_scale hooks."""
        bs = min(batch_size or self.default_bs, self.default_bs) if self.offload_early_mlps else (batch_size or self.default_bs)
        out_logits = []
        for start in range(0, len(id_lists), bs):
            chunk = id_lists[start:start + bs]
            inp, am = self._pad_batch(chunk)
            handles = hooks_fn(len(chunk), inp.shape[1]) if hooks_fn is not None else []
            if q_inject:
                for l_i, hvl in q_inject.items():
                    def make_qh(items):
                        def fn(mod, args, out):
                            out = out.clone()
                            for hi, v in items:
                                out[:, -1, hi] = out[:, -1, hi] + v.to(device=out.device, dtype=out.dtype)
                            return out
                        return fn
                    handles.append(self.lm.model.layers[l_i].self_attn.q_norm.register_forward_hook(make_qh(hvl)))
            if mlp_scale is not None:
                m_layers, alpha, last_only = mlp_scale
                for l_i in m_layers:
                    def make_mh(a_val, lo):
                        def fn(mod, args, out):
                            if lo:
                                out = out.clone()
                                out[:, -1, :] = out[:, -1, :] * a_val
                                return out
                            return out * a_val
                        return fn
                    handles.append(self.lm.model.layers[l_i].mlp.register_forward_hook(make_mh(alpha, last_only)))
            try:
                lg = self.lm(input_ids=inp, attention_mask=am, use_cache=False).logits[:, -1, :].float().cpu()
                out_logits.extend(lg[i] for i in range(len(chunk)))
            finally:
                for h in handles:
                    h.remove()
                del inp, am
                if self.device == "cuda":
                    torch.cuda.empty_cache()
        return out_logits

    @torch.no_grad()
    def forward_one(
        self,
        ids: list[int],
        *,
        attn_bias: dict[int, list[tuple[list[int], list[int], list[int], float]]] | None = None,
        q_inject: dict[int, list[tuple[int, torch.Tensor]]] | None = None,
        q_replace: dict[int, list[tuple[int, torch.Tensor]]] | None = None,
        q_replace_pos: dict[int, list[tuple[int, list[int], torch.Tensor]]] | None = None,
        k_inject: dict[int, list[tuple[int, list[int], torch.Tensor]]] | None = None,
        k_replace: dict[int, list[tuple[int, list[int], torch.Tensor]]] | None = None,
        mlp_scale: tuple[list[int], float, bool] | None = None,
        z_zero: dict[int, list[int]] | None = None,
        resid_add: tuple[list[int], list[tuple[list[int], float]], dict[int, torch.Tensor]] | None = None,
        resid_replace: dict[int, tuple[list[int], torch.Tensor]] | None = None,
        capture_q_heads: list[tuple[int, int]] | None = None,
        capture_q_pos: list[int] | None = None,
        capture_k_layers: list[int] | None = None,
        need_hidden: bool = False,
        need_eager_attn: bool = False,
    ) -> dict:
        """Single-sequence hooked forward pass covering every causal intervention in one place."""
        n = len(ids)
        inp = torch.tensor([ids], dtype=torch.long, device=self.device)
        handles, captured_q, captured_k = [], {}, {}
        param_dtype = next(self.lm.parameters()).dtype

        prev_impl = getattr(self.lm.config, "_attn_implementation", "sdpa")
        if need_eager_attn and prev_impl != "eager":
            self.lm.config._attn_implementation = "eager"

        # 1. Per-head 4D attention bias / knockout
        if attn_bias:
            base_causal = torch.triu(torch.full((1, 1, n, n), float("-inf"), device=self.device, dtype=param_dtype), diagonal=1)
            for l_idx, specs in attn_bias.items():
                mask_4d = base_causal.expand(1, self.n_heads, n, n).clone()
                for hs, qpos, kpos, bval in specs:
                    if not hs or not kpos:
                        continue
                    qi = torch.tensor(list(range(n)) if not qpos else [(p if p >= 0 else n + p) for p in qpos], dtype=torch.long, device=self.device)
                    ki = torch.tensor([(p if p >= 0 else n + p) for p in kpos], dtype=torch.long, device=self.device)
                    ht = torch.tensor(hs, dtype=torch.long, device=self.device)
                    sub = mask_4d[0][ht[:, None, None], qi[None, :, None], ki[None, None, :]]
                    mask_4d[0][ht[:, None, None], qi[None, :, None], ki[None, None, :]] = torch.where(torch.isfinite(sub), sub + float(bval), sub)
                def make_am(m4):
                    def fn(mod, args, kwargs):
                        if len(args) >= 3:
                            a = list(args); a[2] = m4; return tuple(a), kwargs
                        kw = dict(kwargs); kw["attention_mask"] = m4; return args, kw
                    return fn
                handles.append(self.lm.model.layers[l_idx].self_attn.register_forward_pre_hook(make_am(mask_4d), with_kwargs=True))

        # 2. q_norm inject / replace / positional replace / capture
        cap_by_l: dict[int, list[int]] = {}
        for l_i, h_i in (capture_q_heads or []):
            cap_by_l.setdefault(l_i, []).append(h_i)
        q_layers = set(cap_by_l) | set(q_inject or {}) | set(q_replace or {}) | set(q_replace_pos or {})
        q_cap_pt = torch.tensor(capture_q_pos, dtype=torch.long, device=self.device) if capture_q_pos is not None else None
        for l_idx in q_layers:
            inj = (q_inject or {}).get(l_idx, [])
            rep = (q_replace or {}).get(l_idx, [])
            rpos = [(hi, torch.tensor(pos, dtype=torch.long, device=self.device), mat.to(device=self.device))
                    for hi, pos, mat in (q_replace_pos or {}).get(l_idx, []) if pos]
            cap = cap_by_l.get(l_idx, [])
            def make_q(li, inj_l, rep_l, rpos_l, cap_l):
                def fn(mod, args, out):
                    if cap_l:
                        if q_cap_pt is not None:
                            sub = out[0, q_cap_pt].float().cpu().numpy()
                            for hi in cap_l:
                                captured_q[(li, hi)] = sub[:, hi, :]
                        else:
                            for hi in cap_l:
                                captured_q[(li, hi)] = out[0, -1, hi].float().cpu().numpy()
                    if not (inj_l or rep_l or rpos_l):
                        return out
                    out = out.clone()
                    for hi, v in rep_l:
                        out[0, -1, hi] = v.to(device=out.device, dtype=out.dtype)
                    for hi, pt, mat in rpos_l:
                        out[0, pt, hi, :] = mat.to(dtype=out.dtype)
                    for hi, v in inj_l:
                        out[0, -1, hi] = out[0, -1, hi] + v.to(device=out.device, dtype=out.dtype)
                    return out
                return fn
            handles.append(self.lm.model.layers[l_idx].self_attn.q_norm.register_forward_hook(make_q(l_idx, inj, rep, rpos, cap)))

        # 3. k_norm inject / replace / capture (GQA-exact)
        k_cap_set = set(capture_k_layers or [])
        k_layers = k_cap_set | set(k_inject or {}) | set(k_replace or {})
        for l_idx in k_layers:
            kinj = [(kvh, torch.tensor(pos, dtype=torch.long, device=self.device), v.to(device=self.device))
                    for kvh, pos, v in (k_inject or {}).get(l_idx, []) if pos]
            krep = [(kvh, torch.tensor(pos, dtype=torch.long, device=self.device), mat.to(device=self.device))
                    for kvh, pos, mat in (k_replace or {}).get(l_idx, []) if pos]
            dcap = l_idx in k_cap_set
            def make_k(li, ki_l, kr_l, dc):
                def fn(mod, args, out):
                    if dc:
                        captured_k[li] = out[0].float().cpu().numpy()
                    if not (ki_l or kr_l):
                        return out
                    out = out.clone()
                    for kvh, pt, mat in kr_l:
                        out[0, pt, kvh, :] = mat.to(dtype=out.dtype)
                    for kvh, pt, v in ki_l:
                        out[0, pt, kvh, :] = out[0, pt, kvh, :] + v.to(dtype=out.dtype)
                    return out
                return fn
            handles.append(self.lm.model.layers[l_idx].self_attn.k_norm.register_forward_hook(make_k(l_idx, kinj, krep, dcap)))

        # 4. MLP scaling / z-zeroing / residual stream add & replace
        if mlp_scale is not None:
            m_layers, alpha, last_only = mlp_scale
            for l_idx in m_layers:
                def make_mlp(a_val, lo):
                    def fn(mod, args, out):
                        if lo:
                            out = out.clone(); out[:, -1, :] = out[:, -1, :] * a_val; return out
                        return out * a_val
                    return fn
                handles.append(self.lm.model.layers[l_idx].mlp.register_forward_hook(make_mlp(alpha, last_only)))

        if z_zero:
            for l_idx, hs in z_zero.items():
                cols = [c for h in hs for c in range(h * self.head_dim, (h + 1) * self.head_dim)]
                ct = torch.tensor(cols, dtype=torch.long, device=self.device)
                def make_z(c_t):
                    def fn(mod, args):
                        x = args[0].clone(); x[:, -1, c_t] = 0.0; return (x,) + args[1:]
                    return fn
                handles.append(self.lm.model.layers[l_idx].self_attn.o_proj.register_forward_pre_hook(make_z(ct)))

        if resid_add is not None:
            r_layers, r_groups, vec_map = resid_add
            for l_idx in r_layers:
                if l_idx not in vec_map:
                    continue
                bv = vec_map[l_idx].to(device=self.device, dtype=param_dtype)
                act = [(torch.tensor(pos, dtype=torch.long, device=self.device), float(a)) for pos, a in r_groups if pos and a != 0.0]
                if not act:
                    continue
                def make_ra(act_l, vec):
                    def fn(mod, args, out):
                        is_t = isinstance(out, tuple)
                        h = (out[0] if is_t else out).clone()
                        for pt, av in act_l:
                            h[:, pt, :] = h[:, pt, :] + (av * vec).to(h.dtype)
                        return (h,) + out[1:] if is_t else h
                    return fn
                handles.append(self.lm.model.layers[l_idx].register_forward_hook(make_ra(act, bv)))

        if resid_replace:
            for l_idx, (pos, donor_h) in resid_replace.items():
                pt = torch.tensor(pos, dtype=torch.long, device=self.device)
                dh = donor_h.to(device=self.device, dtype=param_dtype)
                def make_rr(p_t, d_h):
                    def fn(mod, args, out):
                        is_t = isinstance(out, tuple)
                        h = (out[0] if is_t else out).clone()
                        h[0, p_t, :] = d_h.to(h.dtype)
                        return (h,) + out[1:] if is_t else h
                    return fn
                handles.append(self.lm.model.layers[l_idx].register_forward_hook(make_rr(pt, dh)))

        try:
            out = self.lm(input_ids=inp, output_hidden_states=need_hidden, output_attentions=need_eager_attn, use_cache=False)
            res = dict(logits=out.logits[0, -1].float().cpu(), captured_q=captured_q, captured_k=captured_k)
            if need_hidden:
                res["hidden"] = [out.hidden_states[l + 1][0].float().cpu().numpy() for l in range(self.n_layers)]
            if need_eager_attn:
                res["attentions"] = [a[0].float().cpu().numpy() for a in out.attentions]
            return res
        finally:
            for h in handles:
                h.remove()
            if need_eager_attn and prev_impl != "eager":
                self.lm.config._attn_implementation = prev_impl
            del inp
            if self.device == "cuda":
                torch.cuda.empty_cache()

    @torch.no_grad()
    def paired_generate_batch(
        self,
        base_id_lists: list[list[int]],
        donor_id_lists: list[list[int]],
        patch_heads: list[tuple[int, int]] | None,
        *,
        max_new_tokens: int = 240,
        temperature: float = 0.0,
        seed: int = 2026,
        donor_resid_add: tuple[list[int], list[list[int]], list[list[int]], dict[int, torch.Tensor], float] | None = None,
        shared_tail_len: int = 36,
    ) -> list[str]:
        """Batched KV-cached dual-stream paired generation: ONLY `patch_heads` see Donor."""
        B = len(base_id_lists)
        gen = torch.Generator(device=self.device).manual_seed(seed)
        inp_a, am_a = self._pad_batch(base_id_lists)
        cols_by_l: dict[int, torch.Tensor] = {}
        if patch_heads:
            by_l: dict[int, list[int]] = {}
            for l_i, h_i in patch_heads:
                by_l.setdefault(l_i, []).append(h_i)
            for l_i, hs in by_l.items():
                cols_by_l[l_i] = torch.tensor([c for h in hs for c in range(h * self.head_dim, (h + 1) * self.head_dim)],
                                              dtype=torch.long, device=self.device)

        def step_sample(lg_step):
            if temperature <= 0.0:
                return lg_step.argmax(dim=-1)
            return torch.multinomial(torch.softmax(lg_step.float() / temperature, dim=-1), 1, generator=gen).squeeze(-1)

        inp_b, am_b = (self._pad_batch(donor_id_lists) if patch_heads else (None, None))
        saved_z: dict[int, torch.Tensor] = {}
        k_tail = max(1, min(shared_tail_len, inp_a.shape[1], inp_b.shape[1])) if patch_heads else 1

        def run_donor(inp_s, am_s, past_s, *, is_prefill: bool):
            hs = []
            if is_prefill and donor_resid_add is not None:
                r_layers, p1s, p2s, vmap, alpha = donor_resid_add
                ml_b, pdtype = inp_s.shape[1], next(self.lm.parameters()).dtype
                for li in r_layers:
                    if li not in vmap:
                        continue
                    bv = vmap[li].to(device=self.device, dtype=pdtype)
                    def make_dr(vec):
                        def fn(mod, args, out):
                            is_t = isinstance(out, tuple)
                            h = (out[0] if is_t else out).clone()
                            for bi in range(B):
                                off = ml_b - len(donor_id_lists[bi])
                                for pos_l, sgn in ((p1s[bi], +alpha), (p2s[bi], -alpha)):
                                    if pos_l:
                                        pt = torch.tensor([p + off for p in pos_l], dtype=torch.long, device=self.device)
                                        h[bi, pt, :] = h[bi, pt, :] + (sgn * vec).to(h.dtype)
                            return (h,) + out[1:] if is_t else h
                        return fn
                    hs.append(self.lm.model.layers[li].register_forward_hook(make_dr(bv)))
            for li, ct in cols_by_l.items():
                def make_cap(l_i, c_t):
                    def fn(mod, args):
                        saved_z[l_i] = (args[0][:, -k_tail:, c_t] if is_prefill else args[0][:, -1, c_t]).detach().clone()
                    return fn
                hs.append(self.lm.model.layers[li].self_attn.o_proj.register_forward_pre_hook(make_cap(li, ct)))
            try:
                return self.lm(input_ids=inp_s, attention_mask=am_s, past_key_values=past_s, use_cache=True).past_key_values
            finally:
                for h in hs:
                    h.remove()

        def run_base(inp_s, am_s, past_s, *, is_prefill: bool):
            hs = []
            for li, ct in cols_by_l.items():
                def make_pat(l_i, c_t):
                    def fn(mod, args):
                        x = args[0].clone()
                        if is_prefill:
                            x[:, -saved_z[l_i].shape[1]:, c_t] = saved_z[l_i].to(dtype=x.dtype)
                        else:
                            x[:, -1, c_t] = saved_z[l_i].to(dtype=x.dtype)
                        return (x,) + args[1:]
                    return fn
                hs.append(self.lm.model.layers[li].self_attn.o_proj.register_forward_pre_hook(make_pat(li, ct)))
            try:
                return self.lm(input_ids=inp_s, attention_mask=am_s, past_key_values=past_s, use_cache=True)
            finally:
                for h in hs:
                    h.remove()

        past_b = run_donor(inp_b, am_b, None, is_prefill=True) if patch_heads else None
        out_a = run_base(inp_a, am_a, None, is_prefill=True) if patch_heads else self.lm(input_ids=inp_a, attention_mask=am_a, use_cache=True)
        past_a, lg, cur_am_a, cur_am_b = out_a.past_key_values, out_a.logits[:, -1, :], am_a, am_b
        generated, done = [[] for _ in range(B)], [False] * B

        for step in range(max_new_tokens):
            nxt = step_sample(lg)
            for i, tid in enumerate(nxt.tolist()):
                if not done[i]:
                    generated[i].append(tid)
                    if tid in self.eos_ids or (step > 20 and '"probability"' in self.tok.decode(generated[i][-25:]) and "}" in self.tok.decode(generated[i][-4:])):
                        done[i] = True
            if all(done):
                break
            nxt_in = nxt.unsqueeze(1)
            ones = torch.ones((B, 1), dtype=torch.long, device=self.device)
            cur_am_a = torch.cat([cur_am_a, ones], dim=1)
            if patch_heads:
                cur_am_b = torch.cat([cur_am_b, ones], dim=1)
                past_b = run_donor(nxt_in, cur_am_b, past_b, is_prefill=False)
                out_a = run_base(nxt_in, cur_am_a, past_a, is_prefill=False)
            else:
                out_a = self.lm(input_ids=nxt_in, attention_mask=cur_am_a, past_key_values=past_a, use_cache=True)
            past_a, lg = out_a.past_key_values, out_a.logits[:, -1, :]
        return [self.tok.decode(g, skip_special_tokens=True) for g in generated]
