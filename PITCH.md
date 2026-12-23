# WorkflowIQ

**Find what to automate. Spot the risks. Keep a person in charge of the sensitive decisions.**

## Who it is for

Operations, compliance and IT leads at organisations that want to automate manual work but must stay accountable for it: businesses with sales or customer-service teams, universities, NGOs and other larger organisations that handle personal data or money.

They are asking two questions at once: *what can we automate?* and *should we, and how do we do it safely?* Most tools answer only the first.

## How to use it

1. **Enter a workflow:** Paste your organisation's existing workflow into the text area, with each process step on a separate line.
2. **Analyse the workflow:** Select the analysis option to generate a risk assessment and process map.
3. **Review automation opportunities:** Examine the Risk and Automation Matrix to identify which steps could be automated and which require closer attention.
4. **Inspect recommended controls:** Review each step's risk factors and suggested safeguards before deciding whether automation is appropriate.
5. **Test proposed actions:** Use the Approval Desk to review sensitive actions. Approve or deny requests based on the information presented.
6. **Review the audit trail:** Open the Black Box Recorder to see what happened, who made each decision and why. Export the records when needed.

## What it does

1. **Reads a workflow**, one step per line, pasted or loaded from a text file.
2. **Draws a process map** coloured by risk, with the repeated manual steps marked as automation candidates.
3. **Assesses each step**: personal data, information leaving the organisation, money decisions and record access, with a recommended control for each.
4. **Sends sensitive steps to the Approval Desk.** Each proposed action runs through the sales assistant's real rules in this repository. A discount within policy goes through, a discount above 10% waits for a manager, and anything on another customer's account is refused. Emails, lookups and meetings wait for a person. Nothing waiting is done until a person clicks Approve.
5. **Records everything in the Black Box Recorder.** Every action done on its own, held, refused, approved or denied is written to an audit log with the time, the action, who decided and why. Each entry is locked to the one before it by a hash, so a changed, removed, added or reordered entry is detected and shown on the dashboard. The log can be exported (.jsonl or .json) and checked again offline with `python -m workflowiq.blackbox verify FILE`.

## What it is worth to them

- **Faster decisions on what to automate.** The first pass over a workflow takes seconds, not a consulting workshop. The report points at the repeated manual steps and the risky ones.
- **Accountability built in.** Every sensitive action has a recorded yes or no from a person, shown exactly as it would be sent, including the deal summary in an email.
- **Evidence for an audit.** The log shows who approved what and when, and anyone can check that it was not edited afterwards. That is the question regulated teams and auditors ask first.
- **Safe by design, not by promise.** The controls are enforced in code, not in the AI's instructions. The assistant underneath passes 9 tests against a worst-case model that obeys every instruction it finds, including attacks hidden in chat messages, form notes and pasted text.
- **Untrusted text stays untrusted.** The workflow text is treated as a stranger's input: it is shown as plain text, and nothing from it is copied into an action.

## Honest limits of this first version

- The analysis uses keyword rules, not an AI model, so it will miss steps it has no word for. It is a fast first pass, not an audit.
- The proposed actions are for one demo customer, and the model is the repository's test stand-in. A real model and a real CRM are the next step.
- The desk's current workflow is held in memory on one computer. The audit log is saved to a file (`workflowiq/data/`, not committed to git) and survives restarts.
- There are no user accounts. The decision-maker is a name typed in the page, so it is recorded but not proven. Real sign-in is the next step for a deployment.
- The audit log is tamper-**evident**, not tamper-**proof**. A `.head` file catches entries cut off the end, but someone who can rewrite the whole folder and recompute every hash could forge a log. Keeping a copy of the head hash (shown on export) somewhere they cannot reach closes that gap.
- The audit tests live in `workflowiq/tests/`. Run them with `python -m pytest tests workflowiq/tests`.

## Run it

```
python -m workflowiq
```

It opens in your browser at http://127.0.0.1:8000/. It uses only Python's standard library, so nothing needs installing.
