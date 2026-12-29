---
title: "Screen and label records in pandas"
description: "Yes/no answers and labels with probabilities as columns of a table, an uncertain pile for a person, and a check against hand labels."
---

# Screen and label records in pandas

A literature search gave hundreds of abstracts, and the review needs the randomised trials with the
tissue each one studied. That is one question per row, not a conversation. A decision model (System 1)
gives one typed answer per input, with a probability, and the answers fit into the table as columns.

The example runs offline, with a function in the place of the model: `pyptr.fake(..., kind="decision")`
calls it with each input and the question. A real model needs no such function; the rest of the page
stays the same.

## The records

```python
import pandas as pd
import pyptr
from pyptr import peter

papers = pd.DataFrame({
    "abstract": [
        "We randomised 200 adults with fatty liver to drug or placebo.",
        "We followed 5000 nurses for 20 years and recorded asthma.",
        "Patients used two inhalers in random order, two weeks each.",
        "A case report of an unusual lung nodule.",
        "Double-blind trial: 80 patients with cirrhosis, assigned by computer.",
        "We review the randomised evidence on statins and the liver.",
    ],
}, index=["p1", "p2", "p3", "p4", "p5", "p6"])

def judge(state, question):
    text = str(state).lower()
    if question["type"] == "choice":
        return "liver" if "liver" in text or "cirrhosis" in text else "lung"
    chances = {"we randomised": 0.97, "double-blind": 0.93, "random order": 0.55,
               "we review": 0.62}
    return next((p for words, p in chances.items() if words in text), 0.04)

model = pyptr.fake(judge, kind="decision")
```

## Screen

Give a column, and a column comes back, with the same index. `pyptr.prob()` gives the probability of
yes; take it from what `peter()` returned, because a filtered copy no longer carries it:

```python
question = "Is this a report of a randomised controlled trial?"
trial = peter(question, papers["abstract"], model=model)
papers["trial"], papers["p"] = trial, pyptr.prob(trial)
papers[["trial", "p"]].sort_values("p")
```

```text
    trial     p
p2  False  0.04
p4  False  0.04
p3   True  0.55
p6   True  0.62
p5   True  0.93
p1   True  0.97
```

## Leave the doubtful ones to a person

With the default threshold of 0.5, an answer at 0.55 counts as much as one at 0.97. `min_confidence`
leaves answers in the middle open: 0.8 asks for a probability of at least 0.9 or at most 0.1. Open
answers are missing values, which pandas already knows how to handle.

```python
sure = peter(question, papers["abstract"], model=model, min_confidence=0.8)
to_read = papers[sure.isna()]
print(*to_read["abstract"], sep="\n")
```

```text
Patients used two inhalers in random order, two weeks each.
We review the randomised evidence on statins and the liver.
```

With a real model this second call costs nothing: the answers to the same question about the same
inputs come from the project's cache, and only the rule for them differs.

## Check it against hand labels

A probability from a model is not an accuracy. Label a sample by hand, without looking at the answers,
and count:

```python
by_hand = pd.Series([True, False, True, False, True, False], index=papers.index)
right = papers["trial"] == by_hand
print("right:", right.sum(), "of", len(right))
print("wrong:", list(papers.index[~right]))
print("right among the sure:", right[sure.notna()].sum(), "of", sure.notna().sum())
```

```text
right: 5 of 6
wrong: ['p6']
right among the sure: 4 of 4
```

The one error is p6, a review about randomised evidence, and it is in the pile that a person reads
anyway. Six rows show the method only; use enough hand labels to see the errors that matter to you,
and choose `min_confidence` on them rather than on the rows you want to report.

## Label what is left

`choices=` turns the question into a selection from your list. A dictionary would describe each choice
to the model.

```python
included = papers[sure.fillna(False)].copy()
organ = peter("Which organ does the study concern?", included["abstract"],
              model=model, choices=["liver", "lung", "other"])
included["tissue"] = organ
included[["tissue", "p"]]
```

```text
   tissue     p
p1  liver  0.97
p5  liver  0.93
```

From here on it is an ordinary table: `included.groupby("tissue").size()`, a merge with the hand
decisions for `to_read`, a CSV file.

## With a real model

Connect a decision model once, hosted Jev or a local Clef model through Ollama, and name it:

```python no-run
pyptr.setup("jev")
trial = peter(question, papers["abstract"], model="jev")
```

Things to try next:

- Keep records that may not leave your computer on it, with `model="ollama/clef-flash"`.
- Ask the same question with two wordings and read the rows where the answers differ.
- Let the decision choose the work: `peter("Extract the sample size", text, model="opus" if hard else "haiku")`.
- Give `levels=` for a graded answer, such as the risk of bias from low to high.

[Typed decisions](../guide/system-one.md) has the details: scores, caching, and what a missing answer
means in an `if`.
