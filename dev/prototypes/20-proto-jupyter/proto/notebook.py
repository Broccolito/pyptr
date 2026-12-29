"""Write a session as a Jupyter notebook, one cell at a time, without nbformat."""

import json
import os
import uuid

from .cell import defang

HEAD = '{\n "cells": ['


def lines(text):
    return text.splitlines(keepends=True)


def split(output, count):
    """An output with its text as lists of lines, as nbformat stores it, so that diffs stay readable."""
    data = {
        k: lines(v) if isinstance(v, str) and (k.startswith("text/") or k == "image/svg+xml") else v
        for k, v in output.get("data", {}).items()
    }
    numbered = {"execution_count": count} if output["output_type"] == "execute_result" else {}
    return {**output, **({"data": data} if data else {}), **numbered}


def dump(value, depth):
    """JSON exactly as nbformat writes it, nested `depth` levels deep."""
    text = json.dumps(value, indent=1, sort_keys=True, ensure_ascii=False)
    return text.replace("\n", "\n" + " " * depth)


class Notebook:
    """Each cell is one small write over the end of the file, so the cost does not grow with the notebook."""

    def __init__(self, path, meta):
        self.path, self.count = path, 0
        info = {
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python"},
            "pyptr": meta,
        }
        self.tail = f'\n ],\n "metadata": {dump(info, 1)},\n "nbformat": 4,\n "nbformat_minor": 5\n}}\n'.encode()
        with open(path, "xb") as file:
            file.write(HEAD.encode() + self.tail)

    def markdown(self, text, **meta):
        self._add({"cell_type": "markdown", "metadata": {"pyptr": meta}, "source": lines(defang(text))})

    def code(self, source, outputs=(), failed=False, **meta):
        self.count += 1
        tags = {"tags": ["raises-exception"]} if failed else {}
        self._add(
            {
                "cell_type": "code",
                "execution_count": self.count,
                "metadata": {"pyptr": meta, **tags},
                "outputs": [split(o, self.count) for o in outputs],
                "source": lines(source),
            }
        )

    def _add(self, cell):
        cell["id"] = uuid.uuid4().hex[:8]
        with open(self.path, "r+b") as file:
            file.seek(-len(self.tail), os.SEEK_END)
            if file.read() != self.tail:  # saved by an editor meanwhile: take its version of the file
                return self._rewrite(cell)
            file.seek(-len(self.tail), os.SEEK_END)
            first = file.tell() == len(HEAD)
            file.write(("" if first else ",").encode() + ("\n  " + dump(cell, 2)).encode() + self.tail)

    def _rewrite(self, cell):
        with open(self.path, encoding="utf-8") as file:
            book = json.load(file)
        book["cells"].append(cell)
        with open(f"{self.path}.tmp", "w", encoding="utf-8") as file:
            file.write(dump(book, 0) + "\n")
        os.replace(f"{self.path}.tmp", self.path)
