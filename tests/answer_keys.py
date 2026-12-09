"""The key of each job in the fake answers of the scoring tests (9 December 2026).

Since 9 December 2026 every verdict of the scoring model repeats the key of the
job at its index (scorer._job_keys), and a verdict without its job's key is not
applied. The fakes of the tests written before then answer by index alone; they
pass their answers through these helpers, which put in the key of the job at
each index, as the model is asked to. An entry without a usable index gets no
key (it is not applied either way), and text that is no answer stays as it is.
The tests of the key check itself (tests/test_fixes_1209_score_keys.py) build
their answers by hand, wrong keys included.
"""
import copy
import json
import re

_KEY_LINE = re.compile(r"^    Key: (\S+)$", re.M)


def keys_in(prompt) -> list:
    """The keys of a request in the order of its jobs. `prompt` is the user
    text or the keyword arguments of the request."""
    if isinstance(prompt, dict):
        prompt = prompt["messages"][0]["content"]
    return _KEY_LINE.findall(prompt or "")


def keyed_entries(entries, prompt) -> list:
    """Verdicts with the key of the job at their index in front."""
    keys = keys_in(prompt)
    out = []
    for entry in entries:
        i = entry.get("index") if isinstance(entry, dict) else None
        if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < len(keys) and "key" not in entry:
            entry = {"key": keys[i], **entry}
        out.append(entry)
    return out


def keyed_text(text, prompt):
    """An answer text (an object with "scores" or a bare list, also in a ```json
    fence) with the keys put in; any other text unchanged."""
    m = re.fullmatch(r"(\s*```(?:json)?\s*)?(.*?)(\s*```\s*)?", text, re.S)
    head, body, tail = m.group(1) or "", m.group(2), m.group(3) or ""
    try:
        data = json.loads(body)
    except ValueError:
        return text
    if isinstance(data, dict) and isinstance(data.get("scores"), list):
        data = dict(data, scores=keyed_entries(data["scores"], prompt))
    elif isinstance(data, list):
        data = keyed_entries(data, prompt)
    else:
        return text
    return head + json.dumps(data) + tail


def keyed_response(response, prompt):
    """A copy of a fake response with the keys put into its answer. The text
    blocks are read together (an answer may be split over several) and keep
    their number and, all but the last, their lengths; other blocks stay."""
    content = list(getattr(response, "content", None) or [])
    texts = [k for k, b in enumerate(content)
             if getattr(b, "type", "text") == "text" and isinstance(getattr(b, "text", None), str)]
    if not texts:
        return response
    whole = "".join(content[k].text for k in texts)
    new = keyed_text(whole, prompt)
    if new == whole:
        return response
    at = 0
    for n, k in enumerate(texts):
        size = len(content[k].text) if n < len(texts) - 1 else len(new) - at
        block = copy.copy(content[k])
        block.text = new[at:at + size]
        content[k] = block
        at += size
    out = copy.copy(response)
    out.content = content
    return out
