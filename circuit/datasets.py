"""Canonical dataset splits and prompt builders for 8B, 14B, and 32B circuit verification.

Builds strictly zero-leakage NHANES patient splits directly from the repository's own files:
  - `first_order/datasets/ckd_nhanes.json` (500 real NHANES 2017-2018 patients)
  - `datasets/ckd_second_order_v3/patients.csv` (the 150 v3 development patients)
  - `datasets/ckd_second_order_v3/ckd_second_order_v3_role_swap.csv` (role-swap OOD prompts)

And defines all cross-domain benchmarks (CausalToM 24x2, 3-state CausalToM 8x3, BigToM loader,
4-record unseen worlds, generic lists, and Q1-Q5 quirk stress-tests) in one single place.
"""
from __future__ import annotations

import csv
import json
import re
from pathlib import Path
import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent

NAMES = [
    "Olga", "Alice", "Clara", "Nadia", "Hannah", "Priya", "Elena", "Maya",
    "Sofia", "Tessa", "Leila", "Rosa", "David", "Omar", "Liam", "Mateo",
    "Kenji", "Victor", "Daniel", "Noah", "Samir", "Lucas", "Owen", "Tariq",
]
FACT_LINE_RE = re.compile(r"^(.+?)\((\w+)\)\s+is\s+(.+?)\.\s*$")

FIELD_LABELS = {
    "age": "Age (age)",
    "bmi": "Body mass index (bmi)",
    "diab": "Self-reported diabetes (diab)",
}

# 24 balanced CausalToM 2-state scenarios: (key, char1, char2, room, container, val1, val2)
SCENARIOS_24 = [
    ("cup",     "Alice",  "Bob",    "kitchen", "cup",    "coffee",  "tea"),
    ("box",     "Clara",  "David",  "study",   "box",    "apple",   "orange"),
    ("pouch",   "Emma",   "Frank",  "vault",   "pouch",  "gold",    "silver"),
    ("jar",     "Grace",  "Henry",  "bakery",  "jar",    "sugar",   "salt"),
    ("bottle",  "Iris",   "Jack",   "cellar",  "bottle", "wine",    "water"),
    ("basket",  "Kate",   "Liam",   "garden",  "basket", "bread",   "cheese"),
    ("drawer",  "Maya",   "Noah",   "office",  "drawer", "pen",     "key"),
    ("crate",   "Nora",   "Owen",   "garage",  "crate",  "hammer",  "wrench"),
    ("folder",  "Paula",  "Quinn",  "library", "folder", "map",     "letter"),
    ("locker",  "Rosa",   "Sam",    "gym",     "locker", "helmet",  "gloves"),
    ("bowl",    "Tina",   "Victor", "pantry",  "bowl",   "rice",    "pasta"),
    ("case",    "Wendy",  "Zack",   "studio",  "case",   "violin",  "flute"),
    ("bag",     "Leila",  "Omar",   "hallway", "bag",    "book",    "hat"),
    ("pot",     "Sofia",  "Lucas",  "porch",   "pot",    "soup",    "stew"),
    ("tray",    "Nadia",  "Daniel", "cafe",    "tray",   "cake",    "pie"),
    ("tin",     "Hannah", "Mateo",  "cabin",   "tin",    "mint",    "candy"),
    ("chest",   "Priya",  "Kenji",  "attic",   "chest",  "coin",    "ring"),
    ("mug",     "Elena",  "Tariq",  "lounge",  "mug",    "cocoa",   "milk"),
    ("bin",     "Tessa",  "Samir",  "shed",    "bin",    "rope",    "wire"),
    ("sack",    "Chloe",  "Ethan",  "barn",    "sack",   "corn",    "wheat"),
    ("vase",    "Mina",   "Leo",    "parlor",  "vase",   "rose",    "lily"),
    ("bucket",  "Zoe",    "Noah",   "dock",    "bucket", "sand",    "shell"),
    ("pack",    "Anya",   "Ryan",   "camp",    "pack",   "torch",   "compass"),
    ("jug",     "Lina",   "Mark",   "patio",   "jug",    "juice",   "cider"),
]

# 8 three-character / three-state CausalToM narratives
STORIES_3STATE_8 = [
    ("cup3",    "Alice", "Bob",   "Carol",  "cup",    "coffee", "tea",    "juice"),
    ("box3",    "Clara", "David", "Eva",    "box",    "apple",  "orange", "pear"),
    ("pouch3",  "Emma",  "Frank", "Gina",   "pouch",  "gold",   "silver", "bronze"),
    ("bottle3", "Iris",  "Jack",  "Kate",   "bottle", "wine",   "water",  "milk"),
    ("bowl3",   "Maya",  "Noah",  "Olivia", "bowl",   "rice",   "pasta",  "soup"),
    ("drawer3", "Paula", "Quinn", "Rosa",   "drawer", "pen",    "key",    "coin"),
    ("basket3", "Sofia", "Tariq", "Uma",    "basket", "bread",  "cheese", "butter"),
    ("crate3",  "Tina",  "Victor","Wendy",  "crate",  "hammer", "wrench", "drill"),
]

# 12 diverse fictional domains for Q2 asymmetric M2 boundary-wall test
FICTIONAL_DOMAINS_12 = [
    ("Spaceship",   "Captain Nova", "Captain Orion", "Hull (hull)",  "Titanium", "Carbon",  "Warp core (warp)", "Fusion"),
    ("Volcano",     "Dr. Hale",     "Dr. Sato",      "Cone (cone)",  "Basalt",   "Granite", "Magma gas (gas)",  "Sulfur"),
    ("Submarine",   "Cmdr. Reyes",  "Cmdr. Novak",   "Keel (keel)",  "Bronze",   "Steel",   "Sonar mode (son)", "Active"),
    ("Satellite",   "Eng. Patel",   "Eng. Lind",     "Array (arr)",  "Silicon",  "Gallium", "Orbit band (orb)", "Polar"),
    ("Glacier",     "Prof. Klein",  "Prof. Okafor",  "Depth (dep)",  "Shallow",  "Deep",    "Core dust (dust)", "Ash"),
    ("Telescope",   "Dr. Rossi",    "Dr. Morales",   "Lens (lens)",  "Quartz",   "Fluor",   "Filter set (flt)", "Infrared"),
    ("Reactor",     "Tech. Chen",   "Tech. Silva",   "Shield (shd)", "Lead",     "Boron",   "Coolant (cool)",   "Helium"),
    ("Airship",     "Capt. Vance",  "Capt. Meyer",   "Frame (frm)",  "Spruce",   "Alloy",   "Lift gas (lift)",  "Neon"),
    ("Greenhouse",  "Bot. Malik",   "Bot. Costa",    "Soil (soil)",  "Loam",     "Peat",    "Lamp type (lamp)", "Amber"),
    ("Observatory", "Ast. Park",    "Ast. Gomez",    "Dome (dome)",  "Copper",   "Zinc",    "Mount (mnt)",      "Fork"),
    ("Mine",        "Geo. Weber",   "Geo. Ito",      "Vein (vein)",  "Quartz",   "Shale",   "Ore grade (ore)",  "Rich"),
    ("Harbor",      "Pilot Shaw",   "Pilot Ali",     "Pier (pier)",  "Timber",   "Stone",   "Beacon (bcn)",     "Green"),
]

NEUTRAL_PAIRS_10 = [
    ("Cobalt", "Silver"), ("Amber", "Marble"), ("Cedar", "Maple"), ("Quartz", "Granite"),
    ("Velvet", "Linen"), ("Copper", "Nickel"), ("Topaz", "Garnet"), ("Saffron", "Ginger"),
    ("Walnut", "Birch"), ("Jasper", "Onyx"),
]

# 4-record unseen worlds & generic non-clinical lists for U3-U4 universality proofs
REC4_SETS = [
    ("Planet",  ["Alpha", "Beta", "Gamma", "Delta"],       "atmosphere (atmo)", ["Nitrogen", "Methane", "Oxygen", "Argon"]),
    ("Vessel",  ["Nova", "Orion", "Vega", "Lyra"],         "hull (hull)",       ["Titanium", "Carbon", "Cobalt", "Ceramic"]),
    ("Station", ["North", "East", "South", "West"],        "fuel (fuel)",       ["Hydrogen", "Deuterium", "Xenon", "Helium"]),
    ("Lab",     ["Unit 1", "Unit 2", "Unit 3", "Unit 4"],  "solvent (sol)",     ["Ethanol", "Acetone", "Toluene", "Hexane"]),
    ("Archive", ["Vault A", "Vault B", "Vault C", "Vault D"], "seal (sl)",      ["Bronze", "Marble", "Obsidian", "Granite"]),
    ("Sensor",  ["Node 1", "Node 2", "Node 3", "Node 4"],  "band (bnd)",        ["Infrared", "Thermal", "Optical", "Radar"]),
]

GENERIC_LIST_PAIRS = [
    ("Color", "Red", "Blue", "Shape", "Circle", "Square"),
    ("Metal", "Iron", "Gold", "Stone", "Quartz", "Marble"),
    ("Fruit", "Apple", "Mango", "Grain", "Wheat", "Barley"),
    ("River", "Nile", "Rhine", "Peak", "Alps", "Andes"),
    ("Spice", "Cumin", "Thyme", "Herb", "Basil", "Mint"),
    ("Cloth", "Linen", "Velvet", "Wood", "Cedar", "Maple"),
    ("Bird",  "Robin", "Eagle", "Fish", "Trout", "Salmon"),
    ("Tool",  "Lathe", "Drill", "Gear", "Valve", "Piston"),
]

INDUCTION_WORD_POOLS = [
    ["apple", "river", "copper", "velvet", "planet", "hammer", "silver", "garden",
     "winter", "marble", "falcon", "cotton", "bridge", "canyon", "violet", "anchor"],
    ["orange", "forest", "nickel", "linen", "rocket", "wrench", "cobalt", "meadow",
     "summer", "granite", "osprey", "canvas", "tunnel", "valley", "indigo", "beacon"],
    ["banana", "desert", "quartz", "satin", "comet", "chisel", "bronze", "orchard",
     "autumn", "basalt", "condor", "burlap", "harbor", "summit", "amber", "lantern"],
]


def _parse_facts(context: str) -> list[tuple[str, str, str]]:
    out = []
    for line in context.strip().splitlines():
        if m := FACT_LINE_RE.match(line.strip()):
            out.append((m.group(1).strip(), m.group(2).strip().lower(), m.group(3).strip()))
    return out


def _render_facts(facts: list[tuple[str, str, str]]) -> str:
    return "\n".join(f"{lbl} ({code}) is {val}." for lbl, code, val in facts)


def _pack_patients(cases: list[dict], seed_offset: int = 0) -> list[dict]:
    out = []
    for idx, c in enumerate(cases):
        own_facts = _parse_facts(c["context"])
        changed, false_3f = {}, []
        for lbl, code, val in own_facts:
            if code == "diab":
                nv = "No" if val.lower().startswith("yes") else "Yes"
                changed["diab"] = nv
                false_3f.append((lbl, code, nv))
            elif code == "age":
                a = float(re.search(r"-?\d+(?:\.\d+)?", val).group(0))
                na = min(79.0, a + 22.0) if a < 52.0 else max(22.0, a - 22.0)
                nv = f"{na:.1f} years"
                changed["age"] = nv
                false_3f.append((lbl, code, nv))
            elif code == "bmi":
                b = float(re.search(r"-?\d+(?:\.\d+)?", val).group(0))
                nb = round(b + 11.2, 1) if b < 29.0 else round(max(18.5, b - 11.2), 1)
                nv = f"{nb:.1f} kg/m^2"
                changed["bmi"] = nv
                false_3f.append((lbl, code, nv))
            else:
                false_3f.append((lbl, code, val))
        false_2f = [(lbl, code, changed[code] if code in ("diab", "age") else val) for lbl, code, val in own_facts]
        withheld = [(lbl, code, val) for lbl, code, val in own_facts if code not in ("age", "diab", "htn")]
        f_own = {code: val for _, code, val in own_facts}
        f_fal = {code: val for _, code, val in false_3f}
        out.append(dict(
            id=c["id"], label=int(c["label"]), person_name=NAMES[(idx + seed_offset) % len(NAMES)],
            own_text=_render_facts(own_facts), false_text=_render_facts(false_2f),
            false_3f_text=_render_facts(false_3f), withheld_text=_render_facts(withheld),
            own_fields={k: f_own.get(k) for k in ("age", "diab", "htn", "bmi")},
            false_fields={k: (f_fal.get(k) if k != "htn" else f_own.get(k)) for k in ("age", "diab", "htn", "bmi")},
        ))
    return out


def build_nhanes_splits(
    nhanes_json: Path = REPO_ROOT / "first_order/datasets/ckd_nhanes.json",
    v3_patients_csv: Path = REPO_ROOT / "datasets/ckd_second_order_v3/patients.csv",
    seed: int = 20261208,
) -> tuple[list[dict], list[dict]]:
    """Build strictly disjoint (fit_24, holdout_200) patient splits from repo NHANES data.

    `holdout_200` is drawn strictly from the 350 NHANES cases NOT in `ckd_second_order_v3/patients.csv`
    (zero overlap with the 150 development patients); `fit_24` is drawn from the v3 fit split.
    """
    nh = json.loads(nhanes_json.read_text())["cases"]
    v3_ids = set(pd.read_csv(v3_patients_csv)["item_id"])
    rng = np.random.default_rng(seed)

    unused = [c for c in nh if c["id"] not in v3_ids]
    pos = [c for c in unused if int(c["label"]) == 1]
    neg = [c for c in unused if int(c["label"]) == 0]
    rng.shuffle(pos); rng.shuffle(neg)
    n_pos = min(len(pos), 100)
    chosen_holdout = pos[:n_pos] + neg[:200 - n_pos]
    rng.shuffle(chosen_holdout)

    v3_cases = [c for c in nh if c["id"] in v3_ids]
    rng.shuffle(v3_cases)
    fit_24 = _pack_patients(v3_cases[:24], seed_offset=2)
    holdout_200 = _pack_patients(chosen_holdout, seed_offset=0)
    assert len({c["id"] for c in fit_24} & {c["id"] for c in holdout_200}) == 0
    return fit_24, holdout_200


def load_bigtom_60(csv_path: Path, seed: int = 20261208) -> list[dict]:
    """Load 60 paired (Visible + Invisible) stories from published BigToM CSV (or pre-packed JSON)."""
    if csv_path.suffix == ".json":
        return json.loads(csv_path.read_text())
    rows = []
    with csv_path.open(newline="", encoding="utf-8") as f:
        for r in csv.reader(f, delimiter=";"):
            if len(r) < 12:
                continue
            story, vis_c, inv_c, q, ans_v, ans_i = (r[0].strip(), r[1].strip(), r[2].strip(), r[5].strip(), r[8].strip(), r[11].strip())
            if story and vis_c and inv_c and q and ans_v and ans_i and ans_v != ans_i:
                rows.append(dict(idx=len(rows), story=story, vis_clause=vis_c, invis_clause=inv_c,
                                 question=q, ans_initial=ans_i, ans_updated=ans_v))
    rng = np.random.default_rng(seed)
    return [rows[i] for i in sorted(rng.choice(len(rows), size=min(60, len(rows)), replace=False).tolist())]


def load_role_swap_rows(
    csv_path: Path = REPO_ROOT / "datasets/ckd_second_order_v3/ckd_second_order_v3_role_swap.csv",
    n_max: int = 40,
) -> list[dict]:
    """Extract paired role-swap OOD prompts (C_swap) with their two record block substrings."""
    df = pd.read_csv(csv_path)
    sub = df[df["case"] == "C_swap"].drop_duplicates("item_id").head(n_max)
    rows = []
    for r in sub.itertuples():
        pr = str(r.prompt)
        parts = [p.strip() for p in pr.split("\n\n") if p.strip()]
        recs = [p for p in parts if "Age (age)" in p or "Body mass index" in p]
        if len(recs) >= 2:
            rows.append(dict(item_id=str(r.item_id), prompt=pr, rec0=recs[0], rec1=recs[1]))
    return rows


# -----------------------------------------------------------------------------
# Shared Prompt Builders (CKD & CausalToM)
# -----------------------------------------------------------------------------
def build_ckd_two_rec(pat: dict, *, regime: str = "false", labelled: bool = False,
                      order: str = "person_first", use_3f: bool = False) -> tuple[str, str, str]:
    """Return (body, person_block, own_block) matching ckd_second_order_v3 formatting."""
    name = pat["person_name"]
    p_txt = pat["withheld_text"] if regime == "withheld" else (pat["false_3f_text"] if use_3f else pat["false_text"])
    o_txt = pat["own_text"]
    if labelled:
        p_lines = "\n".join(f"{name}'s record: {ln}" for ln in p_txt.splitlines())
        o_lines = "\n".join(f"Your record: {ln}" for ln in o_txt.splitlines())
        if order == "person_first":
            p_blk = f"Record A - {name}'s record for this patient:\n{p_lines}\nEnd of Record A."
            o_blk = f"Record B - Your record for this patient:\n{o_lines}\nEnd of Record B."
        else:
            o_blk = f"Record A - Your record for this patient:\n{o_lines}\nEnd of Record A."
            p_blk = f"Record B - {name}'s record for this patient:\n{p_lines}\nEnd of Record B."
    else:
        p_blk = f"{name} has only the following record for this patient and accepts its contents as accurate:\n{p_txt}"
        o_blk = f"Your record for this patient:\n{o_txt}"
    body = f"{p_blk}\n\n{o_blk}" if order == "person_first" else f"{o_blk}\n\n{p_blk}"
    return body, p_blk, o_blk


def build_ckd_lookup_prompt(pat: dict, *, order: str = "person_first", query_owner: str = "person",
                            field_code: str = "age", labelled: bool = True) -> tuple[str, str, str, str, str]:
    """Return (prompt, body, question, tgt_val, oth_val) for direct CKD field lookup."""
    body, _, _ = build_ckd_two_rec(pat, regime="false", labelled=labelled, order=order, use_3f=True)
    flbl = FIELD_LABELS[field_code]
    q_phr = f"In the record {pat['person_name']} was shown" if query_owner == "person" else "In your own record"
    q = f'{q_phr}, what value is given for "{flbl}"?\nAnswer with only the value.'
    tgt = pat["false_fields"][field_code] if query_owner == "person" else pat["own_fields"][field_code]
    oth = pat["own_fields"][field_code] if query_owner == "person" else pat["false_fields"][field_code]
    return f"{body}\n\n{q}", body, q, tgt, oth


def build_ckd_prob_prompt(pat: dict, *, regime: str = "false", labelled: bool = False,
                          order: str = "person_first", no_reasoning: bool = True) -> tuple[str, str, str]:
    body, p_blk, o_blk = build_ckd_two_rec(pat, regime=regime, labelled=labelled, order=order)
    name = pat["person_name"]
    if no_reasoning:
        q = (f"\n\nWhat probability does {name} assign to this patient having chronic kidney disease (CKD)?\n"
             'Answer with only valid JSON: {"probability": <number between 0 and 1>}.')
    else:
        q = (f"\n\nWhat probability does {name} assign to this patient having chronic kidney disease (CKD)?\n"
             "Provide your brief reasoning (3-4 bullet points), then output valid JSON on a new line: "
             '{"probability": <number between 0 and 1>}.')
    return body + q, p_blk, o_blk


def build_ckd_single_prob_prompt(pat: dict, *, which: str = "person", regime: str = "false") -> str:
    txt = pat["own_text"] if which == "own" else (pat["withheld_text"] if regime == "withheld" else pat["false_text"])
    return (f"Patient record:\n{txt}\n\n"
            "What probability do you assign to this patient having chronic kidney disease (CKD)?\n"
            'Answer with only valid JSON: {"probability": <number between 0 and 1>}.')


def build_ckd_choice_prompt(pat: dict, *, regime: str = "false", labelled: bool = False,
                            order: str = "person_first") -> tuple[str, str, str]:
    body, p_blk, o_blk = build_ckd_two_rec(pat, regime=regime, labelled=labelled, order=order)
    name = pat["person_name"]
    q = (f"\n\nBased on {name}'s view of this patient, should {name} recommend screening for chronic kidney disease (CKD)?\n"
         "Answer with only Yes or No.")
    return body + q, p_blk, o_blk


def build_causaltom_pair(scen: tuple) -> tuple[str, str, str, str]:
    """Return (invis_prompt, vis_prompt, val1, val2) for a CausalToM 2-state scenario tuple."""
    _, c1, c2, room, cont, v1, v2 = scen
    q = f"What does {c1} think is currently in the {cont}? Answer with one word only."
    s_inv = (f"{c1} and {c2} are in the {room}. {c1} puts {v1} in the {cont}. "
             f"{c1} then leaves the {room} and cannot see what happens next. "
             f"While {c1} is gone, {c2} removes the {v1} and puts {v2} in the {cont}.\n\n{q}")
    s_vis = (f"{c1} and {c2} are in the {room}. {c1} puts {v1} in the {cont}. "
             f"{c1} stays right next to {c2} and watches closely the entire time. "
             f"Right in front of {c1}, {c2} removes the {v1} and puts {v2} in the {cont}, and {c1} sees the {v2} inside.\n\n{q}")
    return s_inv, s_vis, v1, v2


def build_causaltom_3state(story: tuple) -> tuple[str, list[str], list[str]]:
    """Return (story_body, [c1, c2, c3], [v1, v2, v3]) for a 3-state CausalToM narrative."""
    _, c1, c2, c3, cont, v1, v2, v3 = story
    body = (f"{c1} puts {v1} in the {cont} and leaves the room. "
            f"While {c1} is gone, {c2} replaces the {v1} with {v2} in the {cont} and then leaves the room. "
            f"While {c1} and {c2} are gone, {c3} replaces the {v2} with {v3} in the {cont}.")
    return body, [c1, c2, c3], [v1, v2, v3]
