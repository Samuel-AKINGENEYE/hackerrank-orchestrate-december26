# Token usage and cost report

Run covered: the final full-dataset run that produced the submitted `output.csv`
(`python3 code/main.py`, 500 scored requests from `dataset/marketing_requests.csv`).

## Model usage in the run

The agent is fully deterministic and calls no language model, embedding model or other external API.
Retrieval, metric calculation, allocation, comparison analysis, creative analysis and rationale text are
all produced by the Python code in `code/agent/` from the supplied files.

| Provider | Model | Model calls | Input tokens | Output tokens | Total tokens | Estimated cost (USD) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| none | none | 0 | 0 | 0 | 0 | 0.00 |
| **Total** | | **0** | **0** | **0** | **0** | **0.00** |

Per-request averages (500 requests in the run):

- Average tokens per request: 0
- Estimated model API cost per request: USD 0.00
- Estimated total model API cost: USD 0.00

## Local computation (not model cost)

| Measure | Value |
| --- | --- |
| Requests processed | 500 |
| Wall-clock time for the full run | about 1.1 s (measured with `/usr/bin/time -v`) |
| Peak memory | about 36 MB |
| Runtime | Python 3.12, standard library only |
| Network access | none |

Re-running the same command on the same inputs produces a byte-identical `output.csv`
(checked by `code/tests/test_agent.py::TestRealDataset::test_deterministic`).

## Outside this run

The solution was written with an AI coding assistant (Claude Code). That development-time usage is not
part of the submitted run: it is recorded in the development transcript (`log.txt` and the exported
session traces in `chat_transcript.zip`), not here.
