---
title: "Typed decisions: classify data with LLMs"
description: "Classify text or table rows with an LLM: yes/no answers, labels and scores, one per input, with probabilities."
---

# Typed decisions: classify data with LLMs

An agent (System 2) works in turns, runs code and answers in words. A typed decision model (System 1) answers one
question about each input with a value Python can use: a yes or no, a label or a score, each with its probability. The
answers go straight into `if`, `for`, a filter or a new column.

Ask a decision model when the question is the same for every input and the possible answers are known beforehand: is
this abstract about a trial, which tissue is this, how severe is this event. Ask an agent when the task needs several
steps, code or an explanation. Both are `peter()` calls, and the model you name decides which one you get.

| | Decision model | Agent |
|---|---|---|
| Returns | one value per input, with a probability | a `Session` |
| Requests | one per distinct input, eight at a time | one per step, in order |
| Sees | the inputs themselves | descriptions, and what its code prints |
| Runs code | no | yes, in your Python session |

The examples on this page run without a key. A scripted model stands in for a real one, so the outputs show the
interface and say nothing about how well a model classifies.

```python
import pandas as pd
import pyptr
from pyptr import peter


def scripted(state, question):
    """The probability of yes that the stand-in gives."""
    text = str(state)
    return 0.94 if "randomized" in text else 0.55 if "pilot" in text else 0.07


judge = pyptr.fake(scripted, kind="decision")
```

With a real model, leave out `scripted` and name the model: `model="jev"`. [Choose a decision
model](#choose-a-decision-model) compares the routes.

## Decisions and probabilities

A question without further options is a yes or no question. A list of inputs gives a list of answers in the same
order, and one text gives one answer.

```python
abstracts = [
    "We randomized 200 adults to drug A or placebo for 12 weeks.",
    "We followed 5000 nurses for 20 years and recorded incident diabetes.",
    "A pilot study of 30 patients; the allocation method is not reported.",
]
is_rct = peter("Is this a randomized trial?", abstracts, model=judge)

print(list(is_rct))
print(is_rct.prob)
print([text[:24] for text, yes in zip(abstracts, is_rct) if yes])
```

```text
[True (p=0.94), False (p=0.07), True (p=0.55)]
[0.94, 0.07, 0.55]
['We randomized 200 adults', 'A pilot study of 30 pati']
```

An answer is yes when P(yes) reaches `threshold`, which is 0.5 unless you set it. The value keeps what the model said:

| On an answer | For a yes or no |
|---|---|
| `answer.prob` | P(yes) |
| `answer.probs` | the probability of `False` and of `True` |
| `answer.confidence` | distance from undecided, `abs(2 * P(yes) - 1)`: 0 at 0.5, 1 at 0 or 1 |
| `answer.meta` | the model, date, cost and errors of the call |

Python does not allow a subclass of `bool`, so a yes or no is an `int` that prints as `True` or `False`. It counts,
filters and compares as you expect, but `answer is True` is never true. Write `if answer`.

The probability is the model's own statement. Whether 0.9 means right nine times out of ten is a question about your
data: [check it against hand labels](#check-the-answers-against-hand-labels).

## Structured inputs and batch shape

What you pass decides how many answers you get.

| Input | Answers |
|---|---|
| a text, number, dict, dataclass or any other single object | one |
| a list, tuple, range, generator or 1-D array | one per element, as `Decisions` |
| a pandas or polars Series | one per element, as a Series |
| a pandas or polars DataFrame | one per row, as a Series |

`answers.to_pandas()` and `answers.to_polars()` make a Series of the answers of a list.

A pandas result has the index of its input, so it filters the table it came from and joins it as a column. Inside
`assign()`, a whole classification is one line of a method chain:

```python
papers = pd.DataFrame(
    {"abstract": abstracts, "n": [200, 5000, 30]},
    index=["trial", "cohort", "pilot"],
)
screened = papers.assign(
    rct=lambda d: peter("Is this a randomized trial?", d["abstract"], model=judge)
)
screened[["n", "rct"]]
```

```text
           n    rct
trial    200   True
cohort  5000  False
pilot     30   True
```

The column holds plain values (`boolean`, `category` for labels, `float64` for scores), so it can be grouped, saved
and plotted like any other. `pyptr.prob()` gives the probabilities on the same index, from the Series as `peter()`
returned it:

```python
answers = peter("Was allocation randomized?", papers, model=judge)
probabilities = papers.assign(
    p=pyptr.prob(answers), sure=pyptr.prob(answers, "confidence")
)
probabilities[["n", "p", "sure"]]
```

```text
           n     p  sure
trial    200  0.94  0.88
cohort  5000  0.07  0.86
pilot     30  0.55  0.10
```

Here the input was the table itself, and the model judged each row as a record of `abstract` and `n`. Drop the columns
the question does not need: they cost tokens and can mislead. A filtered or edited Series no longer carries
probabilities, so take them first and filter both. polars columns work in the same way, as in
`df.with_columns(peter(...).alias("rct"))`.

Several inputs are combined element by element, and one value goes with every element. A keyword names an input for
the model, which helps when a question compares two things:

```python
def same_name(state, question):
    return 0.9 if state["left"] in state["right"] else 0.1


linked = pyptr.fake(same_name, kind="decision")
same = peter(
    "Do both records describe the same person?",
    left=["Ada Cole", "Ben Ito"],
    right=["Ada Cole, b. 1961", "Bea Ito, b. 1984"],
    source="two hospital registers",
    model=linked,
)
list(same)
```

```text
[True (p=0.90), False (p=0.10)]
```

To judge a whole table as one input, put it in a dict: `peter("Are the units consistent?", {"table": df})`. Up to 50
rows go in full. A larger table, or a long array or list inside a record, is sent as its
[description](tokens.md#object-descriptions), so pass `df.to_csv()` when the model must see every row. A missing cell
is sent as null, and the model still answers: drop the rows without text before you ask.

## Uncertainty in filters and loops

`min_confidence` says how sure an answer must be. Below it you get `NoAnswer`, or a missing value in a Series, so
doubtful cases go to a person instead of being counted. For a yes or no, `min_confidence=0.8` keeps P(yes) of at least
0.9 or at most 0.1.

<figure markdown="span">
![Diagram: the probabilities of three answers and the band that min_confidence leaves without an answer](../assets/figures/decision-threshold.svg#only-light)
![Diagram: the probabilities of three answers and the band that min_confidence leaves without an answer](../assets/figures/decision-threshold.svg#dark)
<figcaption>A yes or no decision, read as P(yes). The default threshold of 0.5 makes each probability True or
False; min_confidence=0.8 gives no answer between 0.1 and 0.9.</figcaption>
</figure>

A `NoAnswer` refuses to be true or false. A missing answer is therefore never read as a no: `if` raises
`NoAnswerError` until your code says what to do with it.

```python
question = "Is this a randomized trial?"
included, by_hand = [], []
for name, text in papers["abstract"].items():
    answer = peter(question, text, model=judge, min_confidence=0.8)
    if isinstance(answer, pyptr.NoAnswer):
        by_hand.append(name)
    elif answer:
        included.append(name)

included, by_hand
```

```text
(['trial'], ['pilot'])
```

One call for all inputs does the same with fewer waits. In a table, a filter drops the missing answers and `isna()`
finds them:

```python
sure = peter(
    "Is this a randomized trial?", papers["abstract"], model=judge, min_confidence=0.8
)
list(papers[sure].index), list(papers[sure.isna()].index)
```

```text
(['trial'], ['pilot'])
```

`uncertain=` replaces the missing answer. It takes a value of the answer's type, `"stop"` to raise an error that holds
all the answers, or a function of the input and the first answer. With a function you can ask a slower, better model
about the doubtful cases only:

```python
careful = pyptr.fake(0.03, kind="decision")
question = "Is this a randomized trial?"
escalated = peter(
    question,
    abstracts,
    model=judge,
    min_confidence=0.8,
    uncertain=lambda state, first: peter(question, state["input"], model=careful),
)
print(list(escalated))
print(len(careful.requests), "request to the careful model")
```

```text
[True (p=0.94), False (p=0.07), False (p=0.03)]
1 request to the careful model
```

An input whose request fails also has no answer. The batch goes on, one warning says how many failed and why, and
`answers.meta["errors"]` gives the reason by position. A single input raises the error, and so does a batch in which
every input fails.

## Choices and scores

`choices=` asks for one label of a list. The answer is a `str`, and `prob` is the probability of the chosen label.
Give a dict to describe the labels, or an `Enum` or a `Literal` your code already has. Include a label such as
`other`, or the model has to choose a wrong one for an input that fits none.

```python
def tissue_of(state, question):
    known = {
        "Biopsy": [0.03, 0.91, 0.03, 0.03],
        "Hepato": [0.88, 0.04, 0.03, 0.05],
        "Cortex": [0.05, 0.05, 0.80, 0.10],
    }
    return known[state["input"][:6]]


samples = pd.Series(
    {
        "s1": "Biopsy of the right lower lobe",
        "s2": "Hepatocytes from a resected liver segment",
        "s3": "Cortex from an epilepsy resection",
    }
)
reader = pyptr.fake(tissue_of, kind="decision")
tissue = peter(
    "Which tissue is this?",
    samples,
    model=reader,
    choices=["liver", "lung", "brain", "other"],
)

print(tissue.to_dict())
print(pyptr.prob(tissue, "probs"))
```

```text
{'s1': 'lung', 's2': 'liver', 's3': 'brain'}
    liver  lung  brain  other
s1   0.03  0.91   0.03   0.03
s2   0.88  0.04   0.03   0.05
s3   0.05  0.05   0.80   0.10
```

With an `Enum` or a `Literal` the answer is still the label, a `str`, and it is not equal to the member of a plain
`Enum`. `answer.member` is the member or the `Literal` value: write `if answer.member is Tissue.LUNG`. A Series holds
labels.

```python
from enum import Enum


class Tissue(Enum):
    LIVER = "liver"
    LUNG = "lung"
    BRAIN = "brain"
    OTHER = "other"


answer = peter("Which tissue is this?", samples["s1"], model=reader, choices=Tissue)
if answer.member is Tissue.LUNG:
    print(answer, answer == Tissue.LUNG)
```

```text
lung False
```

`levels=` asks for a place on an ordered scale. The answer is a `float`, the expected level counted from 0: with three
levels, 1.88 is close to the last one. It is not rounded, so it can rank inputs that would share a level.

```python
def severity(state, question):
    text = str(state)
    if "adrenaline" in text:
        return [0.02, 0.08, 0.90]
    return [0.20, 0.70, 0.10] if "Rash" in text else [0.85, 0.10, 0.05]


nurse = pyptr.fake(severity, kind="decision")
events = ["Mild headache", "Anaphylaxis requiring adrenaline"]
levels = ["mild", "moderate", "severe"]
scores = peter("How severe is this event?", events, model=nurse, levels=levels)

print(list(scores))
print(scores[1].probs)
```

```text
[0.20 (confidence 0.70), 1.88 (confidence 0.82)]
{'mild': 0.02, 'moderate': 0.08, 'severe': 0.9}
```

`returns=` is another way to state the kind of answer, by a type: `bool`, an `Enum` or a `Literal`. `threshold=` is
for yes or no questions; choices and scores have `min_confidence=`. With an `Enum` or a `Literal`,
[`answer.member`](#choices-and-scores) is the member or the value, and the answer itself is the label.

## Three uses in research

**Screen abstracts for a review.** A missed trial is lost for good, while a wrong inclusion costs a minute of reading.
Lower the threshold, so that everything the model does not clearly exclude goes to a reader:

```python no-run
found = peter(
    "Does this abstract report a randomized trial in adults?",
    papers["abstract"],
    model="jev",
    threshold=0.2,
)
to_read = papers[found]
```

**Triage records.** Score each record on a scale you wrote down, then read the worst first. The question sees the
fields it needs and nothing that identifies a person:

```python
reports = pd.DataFrame(
    {
        "event": [
            "Mild headache",
            "Anaphylaxis requiring adrenaline",
            "Rash on both arms",
        ],
        "outcome": ["recovered", "hospital", "ongoing"],
    },
    index=["r1", "r2", "r3"],
)
reports["severity"] = peter(
    "How severe is this event?", reports, model=nurse, levels=levels
)
reports.sort_values("severity", ascending=False)["severity"].round(2)
```

```text
r2    1.88
r3    0.90
r1    0.20
Name: severity, dtype: float64
```

**Label free text.** Turn a notes field into a category once, keep the labels as a column, and do the statistics in
pandas. The dict describes each label in the words of your codebook:

```python no-run
codebook = {
    "cost": "The patient names price, insurance or travel cost",
    "side effects": "Any unwanted effect, also one the patient only fears",
    "no need": "The patient feels well or sees no reason to go on",
    "other": "Any other reason, or none given",
}
survey["reason"] = peter(
    "Why did the patient stop the drug?",
    survey["note"],
    model="jev",
    choices=codebook,
)
survey.groupby("arm")["reason"].value_counts(normalize=True)
```

## Check the answers against hand labels

A classifier is an instrument, and its error rates belong in the methods section. Label a random sample by hand,
before you look at the model's answers, and compare. Here 400 abstracts have labels, and the scripted model is mostly
right but too sure of itself:

```python
import numpy as np

rng = np.random.default_rng(1)
labeled = pd.DataFrame({"abstract": [f"Abstract {i}" for i in range(400)]})
stated = pd.Series(rng.beta(0.3, 0.6, 400).round(2), labeled["abstract"])
labeled["by_hand"] = rng.random(400) < 0.02 + 0.75 * stated.to_numpy()

overconfident = pyptr.fake(
    lambda state, question: stated[state["input"]], kind="decision"
)
question = "Is this a randomized trial?"
answers = peter(question, labeled["abstract"], model=overconfident)
labeled["model"], labeled["p"] = answers, pyptr.prob(answers)

labeled.value_counts(["by_hand", "model"]).sort_index().to_dict()
```

```text
{(False, False): 253, (False, True): 47, (True, False): 21, (True, True): 79}
```

**Choose the threshold on data, not by habit.** Recall is the share of true trials found, and precision the share of
selected abstracts that are trials:

```python
def rates(sample, threshold):
    yes, truth = sample["p"] >= threshold, sample["by_hand"]
    found, trials, selected = (int(x.sum()) for x in (yes & truth, truth, yes))
    recall, precision = found / trials, found / selected
    return {"recall": round(recall, 2), "precision": round(precision, 2)}


tuning, held_out = labeled[:200], labeled[200:]
pd.DataFrame({t: rates(tuning, t) for t in (0.1, 0.3, 0.5, 0.8)}).T
```

```text
     recall  precision
0.1    0.95       0.37
0.3    0.95       0.50
0.5    0.88       0.60
0.8    0.58       0.74
```

A threshold of 0.3 finds as many trials as 0.1 with fewer false ones, and more than 0.5. Choose it here, then report
its rates on the half that played no part in the choice:

```python
rates(held_out, 0.3)
```

```text
{'recall': 0.82, 'precision': 0.55}
```

The recall is lower than in the first half, which is why the second half exists. With the 57 trials of that
half its 95% interval (Wilson) is 0.71 to 0.90: label more abstracts if that is too wide for your question.

**Compare stated with observed probabilities.** Group the answers by P(yes) and count how often the hand label is yes.
A calibrated model gives two equal columns:

```python
bins = pd.cut(labeled["p"], [0, 0.2, 0.4, 0.6, 0.8, 1], include_lowest=True)
table = labeled.groupby(bins, observed=True).agg(
    n=("p", "size"), stated=("p", "mean"), observed=("by_hand", "mean")
)
table.round(2).rename_axis(None)
```

```text
                 n  stated  observed
(-0.001, 0.2]  206    0.04      0.04
(0.2, 0.4]      50    0.29      0.16
(0.4, 0.6]      38    0.49      0.24
(0.6, 0.8]      44    0.71      0.61
(0.8, 1.0]      62    0.92      0.76
```

For the 62 abstracts where this model says 0.92 on average, the hand label is yes in 76%. Its probabilities rank the
abstracts well and should not be read as chances. For labels, `pd.crosstab(by_hand, model)` shows which two the model
confuses, which often means that the question or the codebook is unclear. For scores, compare the ranks:
`by_hand.corr(scores, method="spearman")`. Repeat the check when you change the question, the model or its version.

## Provenance and caching

Each result says where it came from. A list prints a last line with the model, its calibration and the date, and
`.meta` has the rest:

```python
for field in ("ref", "question", "calibrated", "requests", "errors"):
    print(f"{field}: {is_rct.meta[field]}")
```

```text
ref: fake/scripted
question: Is this a randomized trial? The input is in `input`.
calibrated: None
requests: 3
errors: {}
```

`meta["model"]` is the version that answered, such as `jev-1.14.0` when you asked for `jev`. `calibrated` is `None`,
unknown, for a decision model, and `False` for [emulation](#choose-a-decision-model). `meta["usage"]` has the tokens
and the cost. On a pandas result, `answers.attrs["pyptr"]` holds the model, question, date and errors. The date is
the day on which the model answered, also for an answer from the cache; when the answers are of different days it is the
first and the last, as in `2026-03-01 to 2026-12-29`.

Answers are cached by input, because the same question about the same record should not be paid for twice, or answered
differently in a rerun. Adding rows asks only about the new ones, and equal inputs in one call are asked once:

```python no-run
first = peter("Is this a randomized trial?", abstracts, model="jev")
more = peter(
    "Is this a randomized trial?",
    [*abstracts, "A case report of one patient."],
    model="jev",
)
more.meta["cached"]  # [True, True, True, False]
```

The cache is in `.pyptr/cache/s1/` of the project, or in memory outside a project. A file holds the answer and a
salted hash, never the question or the input. The model, the question, its options and the names of the inputs are
part of the key. `threshold`, `min_confidence` and `uncertain` are not: change them freely, and no request is made. A
scripted model is not cached.

- `replay="live"` asks again; `"off"` does not. `replay="replay"` never asks: an answer that is not in the cache raises `ReplayError`.
- Cached answers need no key, no consent and no network. With `pyptr.config(cache_commit=True, scope="user")` Git
  takes the answers with the project, and a colleague who clones it runs the same script to the same labels without a
  model. Stored answers of a cloned project are used as they are, like the outputs of
  a notebook. Use `replay="live"` to ask again when you do not know who made them.
- `jev` names the latest version, so old answers stay valid when a new version appears. Name a version, such as
  `typesafe/jev-1.14.0`, when all the answers must come from one.
- `pyptr.cache.info()` shows the size, `pyptr.cache.prune(days=90)` removes what was not used for that long, and
  `pyptr.cache.clear()` removes everything.

**Cost.** The hosted Jev costs 0.042 US dollars per million input tokens and nothing for output, at the prices of December
2026. An abstract with its question is about 400 tokens, so 10,000 of them cost about 0.17 US dollars. Ask about ten first
and read `answers.meta["usage"].cost`; `budget={"cost": 1}` stops a batch at a limit, and the answers so far stay in
the cache. Clef on your own computer costs nothing per call.

## System 1 routes or judges System 2

Decisions are ordinary values, so they connect to agents by ordinary code. A cheap question can choose the model for
an expensive task:

```python
hard = pyptr.fake(
    lambda state, _: 0.9 if "mixed" in state["input"] else 0.1, kind="decision"
)
fast = pyptr.fake("Renamed.")
strong = pyptr.fake("A random intercept per subject fits the design.")

for task in ["Rename a column.", "Choose a mixed model for repeated measurements."]:
    demanding = peter("Does this task need the stronger model?", task, model=hard)
    print(peter(task, model=strong if demanding else fast).text)
```

```text
Renamed.
A random intercept per subject fits the design.
```

To judge what an agent did, ask a decision model on its session. It receives the status, the type of the returned
value and the last answer, in at most 2,000 characters, and the session gets no turn:

```python
writer = pyptr.fake("Drug A lowered blood pressure.")
reviewer = pyptr.fake(0.94, kind="decision")
session = peter("Summarize the trial in one sentence.", model=writer)
verdict = session("Does the answer name an outcome?", model=reviewer)
verdict, session.turns
```

```text
(True (p=0.94), 1)
```

This judges the text of the answer. It does not check the calculation: test numbers in Python.

An agent can ask decision models too, from the code it writes. It then screens thousands of notes without reading them
into its own context, and works on the ones that remain. pyptr tells the agent about this when a decision model is set
up. The session that asked pays, within its budget:

```python
notes = [
    f"Visit {i}: {'fever and cough' if i % 4 == 0 else 'no complaints'}"
    for i in range(12)
]
fever = pyptr.fake(
    lambda state, _: 0.9 if "fever" in state["input"] else 0.1, kind="decision"
)
code = """
has_fever = peter("Does the patient have a fever?", notes, model=fever)
febrile = [note for note, yes in zip(notes, has_fever) if yes]
"""
agent = pyptr.fake(
    [
        {"name": "python", "args": {"code": code}},
        "3 of 12 visits are febrile, in `febrile`.",
    ]
)

session = peter("Collect the visits with a fever as febrile.", notes, model=agent)
len(febrile), pyptr.usage(session)["requests"]
```

```text
(3, 14)
```

The 14 requests are two of the agent and one for each note.

## Choose a decision model

- **Jev**, a hosted decision model: `model="jev"`, after `pyptr.setup("jev")`. Your inputs go to TypeSafe, or to
  OpenRouter or Vercel under the names `openrouter-jev` and `vercel-jev`.
- **Clef**, on your own computer through Ollama: `model="ollama/clef-flash"`, or the larger `"ollama/clef"`, after
  `ollama pull clef-flash` and `pyptr.setup("ollama/clef-flash")`. Your inputs stay on the computer.
- **Emulation**, in which a chat model writes down probabilities: `model="emulate:haiku"`, with any chat model you have
  set up. Your inputs go to its provider.

| | Jev | Clef | Emulation |
|---|---|---|---|
| Requests at once | 8 | 1 | 8, or 1 with an Ollama model |
| Most labels | 255 | 26 | 255 |
| Most levels | 10 | 26 | 10 |
| Images | no | yes | no |
| Calibrated | unknown | unknown | no |

Take Clef for data that must not leave the computer, Jev for size and speed, and emulation when neither is at hand or
a question needs the knowledge of a large model. Compare them on your hand labels: the check above costs a few hundred
requests. pyptr does not install Ollama or pull models, and Clef needs Ollama 0.35.1 or later.

`pyptr.setup()` also saves the choice, and then `model=` can be left out where the call can only be a decision:

```python no-run
pyptr.setup("jev")
peter("Which tissue?", samples, choices=["liver", "lung", "brain", "other"])
peter("Is this a randomized trial?", abstracts, returns=bool)
```

Without a saved choice pyptr takes Jev when it has a key, then a decision model that a running Ollama offers. A chat
model never answers in its place: with `choices=` and a chat model pyptr raises an error, and emulation has to be
named.

A local Clef model also reads images. A list of `pyptr.Image` gives one answer per image, and `images=` adds images to
every input:

```python no-run
from pathlib import Path

slides = [
    pyptr.Image(path.read_bytes()) for path in sorted(Path("slides").glob("*.png"))
]
peter("Does this slide show necrosis?", slides, model="ollama/clef-flash")
```

## Limits

- The inputs are sent, not described. Everything in a row or a text goes to the provider, with its labels, column names
  and dict keys. API keys and other secrets that pyptr recognizes are replaced, in names as in values. Remove what
  identifies a person, or use Clef.
- A probability is not a measured accuracy. pyptr reports what the model states and never says it is calibrated.
- Confidence for choices and scores follows the formula of each engine. The probabilities 0.90, 0.05 and 0.05 are 0.85
  on Jev and 0.64 on Clef, so set `min_confidence` again when you change the engine.
- An input that is longer than the model can read has no answer. Jev reads 64,000 tokens, or 32,000 through
  OpenRouter and Vercel, with the question. Split a long document.
- One call takes at most 10,000 inputs (`s1_max_elements`) and sends eight requests at a time (`s1_max_active`). In a
  budget, each request counts as a turn.
- An emulated answer can change from one run to the next. In a test, a text that told the model how to answer got 0.90
  in one run and 0.05 in another.
- Each input is judged alone. The model cannot compare rows, rank them against each other or use the previous answer.
- A batch ends early when the server refuses the key, the credit or the model (HTTP 401, 402 or 404), which raises the
  error, or after 20 failures in a row that are not about an input, which leaves the rest without an answer. The same call
  then asks only for the inputs that have none.
- After Ctrl-C the requests in flight have an unknown cost: the total of the session is `None`, and the closing row shows
  the known part as `at least`.

[Results and inspection](../reference/results.md) lists every attribute of an answer. The other pages build on these
values: [Teams and background work](teams.md), [Token efficiency](tokens.md) and [Models](models.md).
