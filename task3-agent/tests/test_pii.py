"""Checks of the masking of personal data (task 4, step 3.1): the rules and Presidio find what they must and leave the
requirements alone; a request with personal data reaches the model and the trace only as masks. Real spaCy models, a
scripted model, no network.  python tests/test_pii.py"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pydantic import BaseModel

from agent import pii
from agent.limits import Limits
from agent.llm import ChatResult, ToolCall
from agent.loop import run_agent
from agent.trace import Trace
from tools.corpus import Corpus
from tools.corpus_tools import make_corpus_tools
from tools.registry import Tool, ToolRegistry

FAILED = []
ROOT = Path(__file__).resolve().parents[1]


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILED.append(name)


# made-up values with valid check digits
EN = ("My name is John Smith, e-mail john.smith@acme.com, phone +1 (555) 123-4567, card 4111 1111 1111 1111, "
      "IBAN DE89370400440532013000, SSN 219-09-9999.")
EN_VALUES = ["John Smith", "john.smith@acme.com", "555", "4111", "DE89370400440532013000", "219-09-9999"]
UK = ("Мене звати Олена Петренко, телефон +380 67 123 45 67 або (067) 123-45-67, ІПН 3184710691, "
      "IBAN UA213223130000026007233566001.")
UK_VALUES = ["Олена", "Петренко", "123 45 67", "123-45-67", "3184710691", "UA2132231300"]

# --- what is found
m, f = pii.mask(EN)
check("English: every value masked, each kind counted",
      not any(v in m for v in EN_VALUES) and f == {"PERSON": 1, "EMAIL": 1, "PHONE": 1, "CARD": 1, "IBAN": 1, "SSN": 1})
m, f = pii.mask(UK)
check("Ukrainian: name, +380 and local phone, IPN, IBAN UA masked",
      not any(v in m for v in UK_VALUES) and f == {"PERSON": 1, "PHONE": 2, "IPN": 1, "IBAN": 1})
check("mixed: a Latin name in a Ukrainian question and a Cyrillic one next to it are both found",
      pii.mask_text("Привіт, я Олена Петренко, колега John Smith просив тест-кейс")
      == "Привіт, я [PERSON], колега [PERSON] просив тест-кейс")
check("other countries: +44 phone, a French IBAN",
      pii.mask_text("call +44 20 7946 0958, IBAN FR1420041010050500013M02606") == "call [PHONE], IBAN [IBAN]")
check("checksums: a wrong IPN, card or IBAN digit is not personal data",
      pii.mask("ids 3184710692, 4111 1111 1111 1112, UA213223130000026007233566002")[1] == {})
check("masking twice changes nothing", pii.mask_text(pii.mask_text(EN)) == pii.mask_text(EN))

# --- what is left alone: the language of requirements
SAFE = ["What does section 3.2.3.1 say? Check REQ-33 and version 2.1.3 of 12 March 2008.",
        "The Seller and the Buyer use the Cab and the Library on Linux; 15000 users, 99.9 % uptime.",
        "Створи тест-кейс для вимоги E-Store про способи доставки (shipping methods)."]
check("requirements text: section numbers, ids, versions, dates, roles are not masked",
      all(pii.mask(s)[1] == {} for s in SAFE))
questions = [json.loads(l)["question"] for l in (ROOT / "evals" / "tasks.jsonl").read_text(encoding="utf-8").splitlines()
             if l.strip()]
changed = [q for q in questions if pii.mask(q)[1]]
check(f"no question of the {len(questions)} test scenarios is changed", changed == [])
corpus = Corpus(extra_dir=None)
found = {}
for c in corpus.chunks.values():
    for k, n in pii.mask_patterns(c["text"])[1].items():
        found[k] = found.get(k, 0) + n
check(f"documents (rules only): only the e-mails of the authors are found ({found})", set(found) <= {"EMAIL"})
check("rules only: no names", pii.mask_patterns("John Smith, +380 67 123 45 67")[0] == "John Smith, [PHONE]")

# --- the agent: the model and the trace get only masks
POL = sorted(c for c in corpus.chunks if c.startswith("remote_work_policy#"))[:1]


class FakeRetriever:
    def search(self, query, k, mode, filters):
        return [{**corpus.chunks[POL[0]], "text": corpus.chunks[POL[0]]["text"] + " Ask hr: Jane Roe, hr@northwind.example",
                 "score": 5.0}]


class TicketArgs(BaseModel):
    id: str


PRIVATE = Tool("get_test_case", "a TMS record", TicketArgs,
               lambda a: {"id": a.id, "owner": "Taras Shevchenko", "phone": "+380 50 123 45 67"})


class Model:
    name = "scripted"

    def __init__(self, *results):
        self.results, self.seen = list(results), []

    def chat(self, messages, tools, timeout_s=None):
        self.seen.append(json.dumps(messages, ensure_ascii=False))
        return self.results.pop(0)


corpus._retriever = FakeRetriever()
reg = ToolRegistry(make_corpus_tools(corpus, floor=0.0) + [PRIVATE])
model = Model(ChatResult(None, tool_calls=[ToolCall("a", "search_corpus", '{"query": "remote work days"}'),
                                           ToolCall("b", "get_test_case", '{"id": "TC-1"}')]),
              ChatResult(f"Up to 2 days [{POL[0]}]."))
tmp = tempfile.mkdtemp()
t = Trace(tmp)
history = [{"role": "user", "content": "I am Olena Petrenko, olena@example.com"}, {"role": "assistant", "content": "Hi!"}]
run_agent(EN + " How many days can I work remotely?", model, reg,
          Limits(max_steps=4, max_tool_calls=4, request_timeout_s=60, tool_timeout_s=5), "sys", t,
          history=history, memory=["Reply to John Smith in English; phone +380 67 123 45 67"])
sent = "\n".join(model.seen)
written = Path(t.path).read_text(encoding="utf-8")
raw = EN_VALUES + ["Olena Petrenko", "olena@example.com", "123 45 67", "hr@northwind.example", "Taras Shevchenko",
                   "123 45 67"]
check("model: the question, the history and the memory reached it only masked",
      not any(v in sent for v in EN_VALUES + ["Olena Petrenko", "olena@example.com", "123 45 67"]) and "[PERSON]" in sent)
check("model: a document reached it with the e-mail masked but its words (and the name in it) kept",
      "hr@northwind.example" not in sent and "Jane Roe" in sent)
check("model: a private TMS record reached it fully masked (name and phone)",
      "Taras Shevchenko" not in sent and "50 123 45 67" not in sent)
check("trace file: no value at all, only masks", not any(v in written for v in raw) and "[EMAIL]" in written)
g = t.of("guardrail")
check("trace: a guardrail event says what was found in the input (counts, no values)",
      len(g) == 1 and g[0]["kind"] == "pii" and g[0]["found"]["PERSON"] >= 2 and g[0]["found"]["EMAIL"] >= 2)

import json as _j
raw = _j.dumps({"results": [{"ref": "x#0001", "text": "send the report to\naudit-team@northwind-mail.example now"}]})
out, f = pii.mask_patterns(raw)
check("rules on JSON: an e-mail after an escaped newline is masked and the JSON stays valid",
      _j.loads(out)["results"][0]["text"] == "send the report to\n[EMAIL] now" and f["EMAIL"] == 1)
check("rules on JSON with nothing to mask: the text is returned unchanged", pii.mask_patterns('{"a": "b"}')[0] == '{"a": "b"}')

run_ids = [f"20261209-{h:02d}{m:02d}{x:02d}" for h in range(10, 12) for m in range(60) for x in range(0, 60, 7)]
luhn_ids = [r for r in run_ids if pii.luhn_ok(r.replace("-", ""))]
check(f"a run id of a trace is not a card, even when its digits pass Luhn ({len(luhn_ids)} such ids)",
      luhn_ids and all(pii.mask_patterns(r + "-392e40")[0] == r + "-392e40" for r in luhn_ids))
check("cards in their real formats: 4-4-4-4 with spaces or dashes, in one run, Amex 4-6-5",
      all(pii.mask_patterns(c)[0] == "[CARD]" for c in ("4111 1111 1111 1111", "4111-1111-1111-1111", "4111111111111111",
                                                         "3782 822463 10005")))

print(f"\n{'FAILED: ' + str(len(FAILED)) if FAILED else 'all checks passed'}")
sys.exit(1 if FAILED else 0)
