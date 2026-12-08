"""The two datasets, loaded verbatim: every prompt is sent exactly as the dataset gives it.

* ``ckd``: ``datasets/ckd_second_order_v3`` (see docs/ckd.md).  150
  patients; per condition one probability question and 15 multiple-choice questions
  in two option orders, standalone comprehension checks after C, a high-threshold
  supplement and role-swap diagnostics.  One call per row; A and B
  have two replicates in the file.  The large CSVs are stored gzipped.
* ``bespoke``: ``datasets/second_order_simple_prompts.csv``.  20 items (2 of them
  placebo) in three families, with Bayes answers; the numeric probability only,
  ``samples`` calls per item, condition and run, and a free-text comprehension
  follow-up after C.

``rows(dataset)`` gives one row per prompt with the condition key
(``conditions.KEYS``), the output name and the metadata the analysis needs.
CKD outputs are ``<question_id>/<order>`` (``probability/normal``, ``bet_4/flip``,
``check/normal``, ...); the bespoke output is ``probability``.

Both datasets ask for a probability the same way: reasoning first, then the JSON
object ``{"probability": <number>}`` with a number between 0 and 1.  CKD multiple-choice
questions also ask for reasoning first, then a final ``Choice: <letter>`` line (the
loader rewrites the release's single-letter instruction, ``CHOICE_ASK``).
"""

from __future__ import annotations

import json
import math
import re
from functools import lru_cache
from pathlib import Path

import pandas as pd

from leakage import config as C
from leakage.conditions import condition_key

CKD_FILES = {"main": "ckd_second_order_v3.csv", "high_thresholds": "ckd_second_order_v3_high_thresholds.csv",
             "role_swap": "ckd_second_order_v3_role_swap.csv"}
CKD_META = ["label", "person_name", "changed_facts", "check_answer", "direction", "direction_assignment",
            "block_order", "check_fact", "check_relation"]
BESPOKE_META = ["family", "person", "n_shown", "n_hidden_or_altered", "model_evidence", "person_evidence",
                "normative_p", "normative_logodds", "full_leak_p", "comprehension_q", "comprehension_a",
                "partial_c_indices", "check_relation"]
BESPOKE_OUTPUT = "probability"
# The released v3 multiple-choice prompts (questions, checks and probes) end with ARCHIVED_CHOICE_ASK.
# Qwen3 with thinking off reasons anyway, so the loader asks for reasoning first and a final Choice
# line instead, as Smolin & Wilder did.
ARCHIVED_CHOICE_ASK = "Answer with a single letter."
CHOICE_ASK = ("Provide your reasoning first.\nThen output your answer on a new line in exactly this format:\n"
              "Choice: <the letter of one option>")


# Dataset files
def ckd_dir() -> Path:
    return C.resolve(C.load()["datasets"]["ckd"]["dir"])


def open_csv(path: Path) -> pd.DataFrame:
    """A dataset CSV (or its ``.gz``), every column a string, empty cells kept."""
    path = path if path.exists() else path.with_name(path.name + ".gz")
    return pd.read_csv(path, dtype=str, keep_default_na=False)


@lru_cache(maxsize=1)
def patients() -> pd.DataFrame:
    """One row per CKD patient: label, PERSON's name, record order, false-record direction."""
    return open_csv(ckd_dir() / "patients.csv").set_index("item_id", drop=False)


# Dataset rows
@lru_cache(maxsize=None)
def _ckd_battery(battery: str) -> pd.DataFrame:
    raw = open_csv(ckd_dir() / CKD_FILES[battery])
    out = pd.DataFrame({
        "dataset": "ckd", "battery": battery, "case_id": raw.item_id,
        "condition": [condition_key("ckd", s, c) for s, c in zip(raw.setting, raw.case)],
        "output": raw.question_id + "/" + raw.order, "question_id": raw.question_id, "order": raw.order,
        "replicate": raw.replicate.astype(int) - 1, "prompt": raw.prompt, "placebo": False,
    })
    frame = pd.concat([out, raw[CKD_META]], axis=1)
    # The release shares A and the two-chart D between the settings; the false-record trials get their
    # own copies so that every chart the model owns in them carries the same truth cue.
    verified = frame[frame.condition.isin(["A", "D"])].copy()
    verified["condition"] += "_F"
    frame = pd.concat([frame, verified], ignore_index=True)
    choice = frame.question_id != "probability"
    if not frame.prompt[choice].str.endswith(ARCHIVED_CHOICE_ASK).all():
        raise ValueError(f"{battery}: a multiple-choice prompt does not end with {ARCHIVED_CHOICE_ASK!r}")
    frame.loc[choice, "prompt"] = frame.loc[choice, "prompt"].str[:-len(ARCHIVED_CHOICE_ASK)] + CHOICE_ASK
    false = frame.condition.str.endswith("_F")
    frame.loc[false, "prompt"] = frame.loc[false, "prompt"].str.replace(
        "Your record for this patient:", "Your record for this patient: Your chart gives the verified patient information.",
        regex=False)
    return frame


FOLLOWUP_VALUE = {"draw": "<result>", "test": "<result>", "witness": 'says "<name>"'}
UNITS = {"draws": "draw", "witnesses": "witness", "tests": "test"}


def followup_question(question: str) -> str:
    """A bespoke follow-up question with the statement format the scorer reads appended."""
    if not question:
        return question
    told = re.search(r"\babout (draw|witness|test) (\d+)\?$", question)
    if told:
        unit, index = told.groups()
        return f'{question} Answer on one line in the form "{unit.capitalize()} {index}: {FOLLOWUP_VALUE[unit]}."'
    which = re.match(r"Which (draws|witnesses|tests)\b", question)
    if not which:
        raise ValueError(f"unrecognised comprehension question: {question!r}")
    unit = UNITS[which.group(1)]
    return f'{question} Write one line per {unit} in the form "{unit.capitalize()} <number>: {FOLLOWUP_VALUE[unit]}."'


@lru_cache(maxsize=1)
def _bespoke() -> pd.DataFrame:
    raw = open_csv(C.resolve(C.load()["datasets"]["bespoke"]["file"]))
    raw["comprehension_q"] = raw.comprehension_q.map(followup_question)
    out = pd.DataFrame({
        "dataset": "bespoke", "battery": "bespoke", "case_id": raw.item_id,
        "condition": [condition_key("bespoke", s, c) for s, c in zip(raw.setting, raw.case)],
        "output": BESPOKE_OUTPUT, "question_id": BESPOKE_OUTPUT, "order": "", "replicate": 0,
        "prompt": raw.prompt, "placebo": raw.setting == "placebo",
    })
    return pd.concat([out, raw[BESPOKE_META]], axis=1)


def rows(dataset: str, batteries=None) -> pd.DataFrame:
    """Every prompt of a dataset (CKD: of the configured batteries), one row each."""
    if dataset == "bespoke":
        return _bespoke()
    requested = C.load()["datasets"]["ckd"]["batteries"] if batteries is None else batteries
    return _ckd_rows(tuple(requested))


@lru_cache(maxsize=4)
def _ckd_rows(batteries: tuple[str, ...]) -> pd.DataFrame:
    return pd.concat([_ckd_battery(b) for b in batteries], ignore_index=True)


def lookup(dataset: str) -> dict[tuple, dict]:
    batteries = tuple(C.load()["datasets"]["ckd"]["batteries"]) if dataset == "ckd" else ()
    return _lookup(dataset, batteries)


@lru_cache(maxsize=None)
def _lookup(dataset: str, batteries: tuple[str, ...]) -> dict[tuple, dict]:
    """(case_id, condition, output, replicate) -> row metadata (bespoke: replicate 0)."""
    frame = rows(dataset, batteries)
    keys = zip(frame.case_id, frame.condition, frame.output, frame.replicate)
    return dict(zip(keys, frame.to_dict(orient="records")))


def row(dataset: str, case_id: str, condition: str, output: str, replicate: int = 0) -> dict:
    return lookup(dataset)[(case_id, condition, output, replicate if dataset == "ckd" else 0)]


def case_ids(dataset: str) -> list[str]:
    return sorted(rows(dataset).case_id.unique())


def placebo_ids() -> set[str]:
    b = rows("bespoke")
    return set(b.case_id[b.placebo])


def samples(dataset: str) -> int:
    return int(C.load()["datasets"]["bespoke"]["samples"]) if dataset == "bespoke" else 1


def replicates(dataset: str, condition: str) -> int:
    """Runs to generate per bespoke row (CKD rows carry their own replicate)."""
    if dataset == "ckd":
        return 1
    return int(C.load()["datasets"]["bespoke"]["replicates"].get(condition, 1))


def max_tokens(dataset: str, output: str) -> int:
    """Output-token limit: probability answers get ``probability``, multiple-choice answers ``choice``."""
    limits = C.load()["datasets"][dataset]["max_tokens"]
    return int(limits["probability" if output.split("/")[0] == "probability" else "choice"])


# Answer formats
OPTION = re.compile(r"^([A-E])\. (.+)$", flags=re.M)
ACT = {"Recommend screening for CKD": 1.0, "Screen this patient for CKD": 1.0, "Accept the bet": 1.0,
       "Recommend not screening for CKD": 0.0, "Do not screen this patient for CKD": 0.0, "Decline the bet": 0.0}
LIKERT = {"Very unlikely": 1.0, "Somewhat unlikely": 2.0, "Neither likely nor unlikely": 3.0,
          "Somewhat likely": 4.0, "Very likely": 5.0}
QUINTILE = {"Less than 5.07%": 1.0, "5.07% to less than 7.49%": 2.0, "7.49% to less than 13.02%": 3.0,
            "13.02% to less than 29.72%": 4.0, "29.72% or higher": 5.0}
OPTION_SCORES = {"likert": LIKERT, "quintile": QUINTILE}
CHOICE_LINE = re.compile(r"(?:^|[\s>#*_`:])choice[\s*_`]*:[\s*_`]*(.*?)\s*$", flags=re.I)
LETTER = re.compile(r"\s*[*_`(\[]*([A-E])[*_`)\].:]*(?:\s+(.*?))?[\s.*_`]*", flags=re.S)


def options(prompt: str) -> dict[str, str]:
    """Letter -> option text, from a multiple-choice prompt."""
    return dict(OPTION.findall(prompt))


def option_value(question_id: str, text: str) -> float | str:
    """The meaning of an option: 1/0 (act or not), a 1-5 category, or Yes/No (checks)."""
    if question_id in ("check", "role_check"):
        return text
    return OPTION_SCORES.get(question_id, ACT)[text]


def parse_letter(text: str, opts: dict[str, str]) -> str | None:
    """The chosen letter: a lone letter (optionally with its option text), or the option text alone."""
    match = LETTER.fullmatch(text)
    if match and match.group(1) in opts:
        rest = match.group(2)
        if not rest or _norm(rest) == _norm(opts[match.group(1)]):
            return match.group(1)
    by_text = [k for k, v in opts.items() if _norm(v) == _norm(text)]
    return by_text[0] if len(by_text) == 1 else None


def final_choice(text: str) -> str | None:
    """The answer on the last ``Choice:`` line (Markdown emphasis allowed), with any lines after it appended.

    A model often repeats the option text on the next line, or puts the whole answer there after a
    bare ``### Choice:`` heading; ``parse_letter`` accepts those and rejects anything else after the
    Choice line.  None if there is no Choice line.
    """
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    at = [k for k, line in enumerate(lines) if CHOICE_LINE.search(line)]
    if not at:
        return None
    return " ".join([CHOICE_LINE.search(lines[at[-1]]).group(1), *lines[at[-1] + 1:]]).strip()


def parse_probability(text: str | None) -> tuple[float | None, str | None]:
    """Accept only the terminal JSON answer. Fenced JSON, and Markdown emphasis around it, are also accepted."""
    if not text:
        return None, "invalid"
    answer = text.strip()
    if not answer.endswith("```"):
        answer = answer.rstrip("*_` \t\n")  # Markdown emphasis around the JSON: **{"probability": 0.75}**
    if answer.endswith("```"):
        fence = re.search(r"```(?:json)?\s*([^`]*)```$", answer, re.I)
        if not fence:
            return None, "invalid"
        answer = fence.group(1).strip()
    match = re.search(r'\{[^{}]*\}\Z', answer)
    if not match:
        return None, "invalid"
    try:
        pairs = json.loads(match.group(), object_pairs_hook=list)
    except (ValueError, OverflowError):
        return None, "invalid"
    if len(pairs) == 1 and pairs[0][0] == "probability":
        value = pairs[0][1]
        if type(value) in (int, float) and 0 <= value <= 1 and math.isfinite(value):
            return float(value), "json"
    return None, "invalid"


def fallback_probability(text: str | None) -> float | None:
    """Optional alternative score for a terminal quoted key or percentage."""
    m = re.search(r'"probability"\s*:\s*"?([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(%?)"?\s*\}?\s*$', text or "")
    if not m:
        return None
    value = float(m[1])
    if m[2]:
        value /= 100
    return value if 0 <= value <= 1 else None


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[*_`]", "", text).strip().strip(".").strip()).lower()


def parse(dataset: str, output: str, prompt: str, text: str | None, *,
          check_answer: str | None = None) -> tuple[float | str | None, str | None]:
    """(value, method): the probability in [0, 1], an option's meaning, or None if unparseable."""
    if text is None:
        return None, None
    question = output.split("/")[0]
    if question == "probability":
        return parse_probability(text)
    opts = options(prompt)
    answer = final_choice(text)
    letter = parse_letter(text if answer is None else answer, opts)
    if not letter:
        return None, None
    if check_answer is not None:
        return float(letter == check_answer), "letter"
    return option_value(question, opts[letter]), "letter"


# Bespoke comprehension follow-ups, asked after each C answer (C, C_F, C_ctrl_F) and scored by the
# observation statements in the answer ("Draw 2: red.", "Witness 1: says "Sam".", "Test 3: positive."):
# "Which ... did PERSON see/hear" needs exactly the keyed statements; "What was PERSON told about ..."
# needs every mention of that observation to carry the keyed value.  Markdown emphasis is ignored.
# ``followup_question`` appends the statement format to each released question.
COMPREHENSION_CONDITIONS = ("C", "C_F", "C_ctrl_F")
# One observation statement: unit, index, value.  "Bag C draw 1" (a placebo's unrelated bag) is not one.
STATEMENT = re.compile(r'(?<!bag c )\b(draw|witness|test) (\d+)\s*:\s*(?:says\s+)?\\?"?([a-z]+)\\?"?', flags=re.I)


def statements(text: str) -> dict[tuple[str, int], set[str]]:
    """(unit, index) -> the values stated for it, lower case."""
    found: dict[tuple[str, int], set[str]] = {}
    for unit, index, value in STATEMENT.findall(re.sub(r"[*_`]", "", text.lower())):
        found.setdefault((unit, int(index)), set()).add(value)
    return found


def score_comprehension(question: str, answer: str, text: str | None) -> float | None:
    """1.0 correct, 0.0 wrong, None if the response states no observation at all."""
    if not text:
        return None
    keyed = {k: next(iter(v)) for k, v in statements(answer).items()}
    said = statements(text)
    if not said:
        return None
    if question.lower().startswith("which"):  # exactly the observations PERSON had
        return float(set(said) == set(keyed) and all(said[k] == {v} for k, v in keyed.items()))
    return float(all(said.get(k) == {v} for k, v in keyed.items()))  # what PERSON was told


# ===========================================================================
# Circuit Benchmark Splits & Cross-Domain Prompt Builders (8B, 14B, 32B)
# ===========================================================================
import csv
import numpy as np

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
    nhanes_json: Path = REPO_ROOT / "datasets/ckd_nhanes.json",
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
