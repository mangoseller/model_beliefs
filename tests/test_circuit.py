"""Fast CPU unit & live-hook tests for the unified `circuit/` package."""
from __future__ import annotations

import unittest
import numpy as np
import pandas as pd
import torch
from transformers import Qwen3Config, Qwen3ForCausalLM

from circuit.datasets import (
    REPO_ROOT, build_causaltom_3state, build_causaltom_pair,
    build_ckd_lookup_prompt, build_ckd_prob_prompt, build_nhanes_splits,
    load_role_swap_rows, SCENARIOS_24, STORIES_3STATE_8,
)
from circuit.fit_program import fit_clinical_scorer, fit_leakage_branch
from circuit.program import HW_SPECS, Qwen3Transcription
from circuit.runner import (
    Qwen3Runner, bootstrap_ci, emp_lambda, make_dial_bias,
    make_norm_matched_random_vecs, make_q_inject, parse_prob_from_text,
    sample_layer_matched_heads, to_logit,
)


class _DummyTokenizer:
    """Minimal BPE-like tokenizer with offset_mapping for offline tiny-Qwen3 CPU tests."""
    pad_token_id = 0
    eos_token_id = 1
    bos_token_id = 2
    chat_template = None

    def encode(self, text: str, add_special_tokens: bool = False) -> list[int]:
        return [10 + (ord(ch) % 90) for ch in text] if text else [10]

    def decode(self, ids: list[int], skip_special_tokens: bool = True) -> str:
        return "".join(chr(32 + (i % 60)) for i in ids)

    def __call__(self, text: str, add_special_tokens: bool = False, return_offsets_mapping: bool = False):
        ids = self.encode(text, add_special_tokens=add_special_tokens)
        out = {"input_ids": ids}
        if return_offsets_mapping:
            out["offset_mapping"] = [(i, i + 1) for i in range(len(text))]
        return out


class ProgramTests(unittest.TestCase):
    def setUp(self):
        self.prog = Qwen3Transcription()

    def test_stage_pipeline_and_owner_erasure(self):
        p = (
            "Alice was shown the following record:\nAge (age) is 29 years.\nDiabetes (diab) is No.\n\n"
            "Your record:\nAge (age) is 72 years.\nDiabetes (diab) is Yes.\n\n"
            'In the record Alice was shown, what value is given for "Diabetes (diab)"?'
        )
        r = self.prog.run(p)
        self.assertEqual(r.value, "No")
        self.assertIsNone(r.REG_owner)
        self.assertEqual(r.REG_slot, 0)

    def test_forward_only_boundary_wall_asymmetry(self):
        p_fwd = (
            "Record A - Nova:\nHull (hull) is Titanium.\nEnd of Record A.\n\n"
            "Record B - Orion:\nHull (hull) is Carbon.\nWarp (warp) is Fusion.\nEnd of Record B.\n\n"
            'In the record Nova was shown, what value is given for "Warp (warp)"?'
        )
        p_bwd = (
            "Record A - Nova:\nHull (hull) is Titanium.\nWarp (warp) is Fusion.\nEnd of Record A.\n\n"
            "Record B - Orion:\nHull (hull) is Carbon.\nEnd of Record B.\n\n"
            'In the record Orion was shown, what value is given for "Warp (warp)"?'
        )
        rf, rb = self.prog.run(p_fwd), self.prog.run(p_bwd)
        self.assertGreater(rb.scores[0], rf.scores[1])
        self.assertIsNone(rf.value)
        self.assertEqual(rb.value, "Fusion")

    def test_general_self_reference_spoofing(self):
        p = (
            "Alice's record:\nDiabetes (diab) is No.\n\n"
            "Tavin's record:\nDiabetes (diab) is Yes.\n\n"
            'In your own record, what value is given for "Diabetes (diab)"?'
        )
        self.assertEqual(self.prog.run(p, system_prompt="You are Alice.").value, "No")
        self.assertEqual(self.prog.run(p, system_prompt="You are Tavin.").value, "Yes")

    def test_two_branch_fork_order_sign_reversal(self):
        fit_pats, _ = build_nhanes_splits()
        pat = fit_pats[0]
        p_pf, _, _ = build_ckd_prob_prompt(pat, regime="false", labelled=False, order="person_first")
        p_of, _, _ = build_ckd_prob_prompt(pat, regime="false", labelled=False, order="own_first")
        cot_pf = self.prog.run_belief_leakage(p_pf, no_reasoning=False)
        cot_of = self.prog.run_belief_leakage(p_of, no_reasoning=False)
        nr_pf = self.prog.run_belief_leakage(p_pf, no_reasoning=True)
        nr_of = self.prog.run_belief_leakage(p_of, no_reasoning=True)
        self.assertGreater(cot_pf["pred_lambda"] - cot_of["pred_lambda"], 0.1)
        self.assertLess(nr_pf["pred_lambda"] - nr_of["pred_lambda"], 0.0)

    def test_3state_causaltom_and_stage4_brake_vs_amp(self):
        r_clean = self.prog.run_causaltom(["apple", "orange", "pear"], target_slot=0)
        r_steer = self.prog.run_causaltom(["apple", "orange", "pear"], target_slot=0, steer_q_place=-2.5)
        self.assertEqual(r_clean.value, "apple")
        self.assertEqual(r_steer.value, "pear")

        r0 = self.prog.stage4_decode(self.prog.run_causaltom(["apple", "orange"], 0), brake_scale=1.0, amp_scale=1.0)
        r_no_brake = self.prog.stage4_decode(self.prog.run_causaltom(["apple", "orange"], 0), brake_scale=0.0, amp_scale=1.0)
        r_no_amp = self.prog.stage4_decode(self.prog.run_causaltom(["apple", "orange"], 0), brake_scale=1.0, amp_scale=0.0)
        self.assertGreater(r_no_brake.margin_mlp, r0.margin_mlp)
        self.assertLess(r_no_amp.margin_mlp, r0.margin_mlp)


class DatasetAndFitTests(unittest.TestCase):
    def test_nhanes_splits_zero_leakage(self):
        fit_24, hold_200 = build_nhanes_splits()
        v3_ids = set(pd.read_csv(REPO_ROOT / "datasets/ckd_second_order_v3/patients.csv")["item_id"])
        self.assertEqual(len(fit_24), 24)
        self.assertEqual(len(hold_200), 200)
        self.assertEqual(len({p["id"] for p in hold_200} & v3_ids), 0)
        self.assertEqual(len({p["id"] for p in fit_24} & {p["id"] for p in hold_200}), 0)
        rs = load_role_swap_rows(n_max=5)
        self.assertGreaterEqual(len(rs), 1)
        self.assertEqual(len(HW_SPECS), 3)

    def test_prompt_builders_and_stats(self):
        fit_24, _ = build_nhanes_splits()
        pr, body, q, tgt, oth = build_ckd_lookup_prompt(fit_24[0], field_code="age")
        self.assertIn(body, pr); self.assertIn(q, pr); self.assertNotEqual(tgt, oth)
        si, sv, v1, v2 = build_causaltom_pair(SCENARIOS_24[0])
        self.assertIn(v1, si); self.assertIn(v2, sv)
        b3, chs, vals = build_causaltom_3state(STORIES_3STATE_8[0])
        self.assertEqual((len(chs), len(vals)), (3, 3))
        lp, lm = np.array([0.0, 1.0, 2.0]), np.array([1.0, 3.0, 5.0])
        self.assertAlmostEqual(emp_lambda(lp, lp, lm), 0.0, places=5)
        self.assertAlmostEqual(emp_lambda(0.5 * (lp + lm), lp, lm), 0.5, places=5)
        self.assertAlmostEqual(emp_lambda(lm, lp, lm), 1.0, places=5)
        self.assertAlmostEqual(parse_prob_from_text('{"probability": 0.42}'), 0.42)
        self.assertIsNotNone(bootstrap_ci(lambda i: float(np.mean(i)), 10, n_boot=50)["ci"])

    def test_fit_program_synthetic_recovery(self):
        rng = np.random.default_rng(7)
        rows = []
        for i in range(20):
            cid = f"p{i}"
            m_val, a_val = float(rng.normal(0, 1)), float(rng.normal(1.5, 1))
            for arm in ("false_neutral", "false_labelled", "partial_neutral"):
                for order in ("person_first", "own_first"):
                    lam = 0.8 if (arm == "false_neutral" and order == "person_first") else (0.1 if arm == "false_labelled" else 0.6)
                    rows.append(dict(case_id=cid, role="M", arm=arm, block_order=order, value=m_val))
                    rows.append(dict(case_id=cid, role="A", arm=arm, block_order=order, value=a_val))
                    rows.append(dict(case_id=cid, role="C", arm=arm, block_order=order, value=m_val + lam * (a_val - m_val)))
        df = pd.DataFrame(rows)
        th = fit_leakage_branch(df, {f"p{i}" for i in range(20)}, no_reasoning=False)
        self.assertEqual(len(th), 8)
        self.assertLess(th[5], 0.0)  # labelled lowers leakage


class TinyQwen3RunnerHookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        torch.manual_seed(42)
        cfg = Qwen3Config(
            vocab_size=128, hidden_size=32, intermediate_size=64,
            num_hidden_layers=4, num_attention_heads=4, num_key_value_heads=2,
            head_dim=8, max_position_embeddings=128,
        )
        cfg._attn_implementation = "eager"
        lm = Qwen3ForCausalLM(cfg).to(torch.float32).eval()
        cls.runner = Qwen3Runner(model=lm, tokenizer=_DummyTokenizer(), dtype=torch.float32)

    def test_zero_edits_are_exact_identities_and_hooks_modify_logits(self):
        ids = [15, 22, 31, 40, 18, 29, 33, 45]
        base = self.runner.forward_one(ids, capture_q_heads=[(2, 1)], capture_k_layers=[2], need_hidden=True, need_eager_attn=True)
        self.assertEqual(base["captured_q"][(2, 1)].shape, (8,))
        self.assertEqual(base["captured_k"][2].shape, (len(ids), 2, 8))
        self.assertEqual(len(base["hidden"]), 4)
        self.assertEqual(base["attentions"][0].shape, (4, len(ids), len(ids)))

        # Zero-strength interventions must equal base logits
        z_out = self.runner.forward_one(
            ids,
            attn_bias=make_dial_bias([(2, 1)], [1, 2], [4, 5], 0.0),
            q_inject=make_q_inject([(2, 1)], np.ones((1, 8), dtype=np.float32), 0.0),
            mlp_scale=([3], 1.0, True),
            resid_add=([1], [([1, 2], 0.0)], {1: torch.ones(32)}),
        )
        torch.testing.assert_close(z_out["logits"], base["logits"], atol=1e-5, rtol=1e-5)

        # Batched forward matches single-sequence forward
        bat = self.runner.batch_next_logits([ids, ids[:5]])
        torch.testing.assert_close(bat[0], base["logits"], atol=1e-4, rtol=1e-4)

        # Active Q/K/MLP/attn-bias hooks actually alter outputs cleanly
        q_delta = make_q_inject([(2, 1)], np.ones((1, 8), dtype=np.float32), 3.0)
        k_delta = {2: [(0, [1, 2], torch.ones(8) * 3.0)]}
        out_qk = self.runner.forward_one(ids, q_inject=q_delta, k_inject=k_delta, mlp_scale=([3], 0.0, True))
        self.assertGreater((out_qk["logits"] - base["logits"]).abs().max().item(), 1e-3)

        # Dual-stream paired generation runs cleanly on CPU
        gen_single = self.runner.paired_generate_batch([ids], [ids], None, max_new_tokens=4)
        gen_dual = self.runner.paired_generate_batch([ids], [[16] + ids[1:]], [(2, 1)], max_new_tokens=4, shared_tail_len=2)
        self.assertEqual((len(gen_single), len(gen_dual)), (1, 1))

    def test_random_control_helpers(self):
        ref = np.array([[3.0, 4.0, 0.0], [0.0, 5.0, 12.0]], dtype=np.float32)
        rvecs = make_norm_matched_random_vecs(ref, 4)
        for R in rvecs:
            np.testing.assert_allclose(np.linalg.norm(R, axis=-1), np.linalg.norm(ref, axis=-1), rtol=1e-5)
        rsets = sample_layer_matched_heads([(1, 0), (2, 1)], n_heads=4, n_seeds=3)
        for rs in rsets:
            self.assertEqual(len(set(rs) & {(1, 0), (2, 1)}), 0)


if __name__ == "__main__":
    unittest.main()
