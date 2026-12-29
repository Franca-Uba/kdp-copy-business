# Kettle & Crayon

**A team of AI agents that helps run a colouring-book business, from the first idea to the marketing. Their work is checked along the way, and a person makes the final call.**

![The workflow page of the live dashboard](docs/images/workflow.png)

## What it does

| Step | What happens |
|---|---|
| **1. Find demand** | Looks at search and sales-rank data to find book ideas people want |
| **2. Write the concept** | Title, angle, keywords and page scenes, compared with competing books |
| **3. Make the cover** | Generates cover options and tests them at thumbnail size |
| **4. Make the inside** | Generates line art, checks its quality and lays out a print-ready PDF |
| **5. Hand over** | Builds a complete publishing package. **A person publishes it by hand** |
| **6. Market it** | Writes, reviews and schedules posts through official APIs |
| **7. Learn** | Tracks results and feeds them back into step 1 |

Three gates (niche, cover, print) can stop a book. If nothing passes, nothing is published that week.

## The agents

![The agents page of the live dashboard](docs/images/agents.png)

Most agents are plain code or rules. AI is used only where judgement or creativity is needed, and its work is checked before it is used.

## What I focused on

- **Agents don't call each other.** Each one reads and writes files, so any step can be inspected, stopped or run again. See the [agent contract](docs/AGENT-CONTRACT.md).
- **AI output is never trusted by default.** Answers must match a fixed format, and code checks and a separate AI reviewer look at drafts before they go out.
- **The system watches itself.** A Supervisor looks for missed runs and failures, and a Truth Auditor checks that the dashboard matches reality.
- **Some actions are off limits.** Spending money and publishing a book always need a person. The rules are in [`data/ceo/policy.json`](data/ceo/policy.json).
- **It works within limits.** It runs on one laptop with little memory and shares one AI plan, so AI jobs take turns.

## Example: choosing a cover

![Three cover options tested at thumbnail size](docs/images/cover-options.png)

Shoppers first see a cover as a small thumbnail, so that is the size the checks care about.

## Where to look in the code

| Path | What is there |
|---|---|
| [`tools/agents/`](tools/agents) | The agents. The `g0` to `g8` prefixes are the agent groups |
| [`tools/agents/ai_runtime.py`](tools/agents/ai_runtime.py) | How every AI job runs: sandboxed, format-checked, retried and logged |
| [`tools/agents/g0_supervisor.py`](tools/agents/g0_supervisor.py) | Finds missed runs and failures |
| [`tools/dashboard.py`](tools/dashboard.py) | The live dashboard |
| [`docs/agents/`](docs/agents) | The written briefs the AI agents work from |
| [`tests/`](tests) | Automated tests, including deliberately broken input |

## Built with

Python, SQLite, Pillow, OpenCV, FFmpeg, Windows Task Scheduler, and Claude for the AI agents. I directed the project and made the product decisions. The code was written with Claude Code.

## About this copy

- This is a showcase copy of a private project. Business data, finished books, private notes and the change history are left out, and private names are replaced.
- It is for reading. It won't run as a working business without the missing data and your own accounts.
- To run the tests: `pip install -r requirements.txt`, then `python -m unittest discover -s tests`. FFmpeg is needed for the video tests. Tests that need the private files are marked as skipped.
- **Status:** the business is currently paused.

© 2026. All rights reserved. Shared for viewing only.
