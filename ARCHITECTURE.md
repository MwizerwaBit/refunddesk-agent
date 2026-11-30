# Architecture

![Refund Desk architecture](screenshots/00-architecture-diagram.png)

Deployed and live in `us-east-1`: AgentCore harness `refunddesk`, Bedrock Guardrail `refunddesk-guardrail`, Lambdas `refunddesk-refund-guard` (hook) and `refunddesk-tool-executor`, DynamoDB `refunddesk-orders` and `refunddesk-escalations` (on-demand), roles `refunddesk-harness-role`, `refunddesk-hook-role` and `refunddesk-tools-role`.

```mermaid
flowchart LR
    U([Customer C1]) -->|prompt| C["client/refunddesk.py<br/>(--customer = signed-in customer)"]
    C -->|"InvokeHarness (SigV4)<br/>runtimeSessionId ≥ 33 chars"| H
    subgraph H["AgentCore harness 'refunddesk'"]
      P["L1 system prompt<br/>L3 allowedTools = @lookup_order, @issue_refund, @escalate_to_human<br/>maxIterations 8 · maxTokens 1024 · timeout 120 s · memory disabled"]
    end
    H -->|ConverseStream| M["Amazon Nova 2 Lite<br/>(us. inference profile)"]
    G["L2 Bedrock Guardrail<br/>PROMPT_ATTACK HIGH · denied topics<br/>card / CVV / AWS keys BLOCK"] --- M
    H -->|"before_tool_call<br/>(sync, failureMode=deny, 5 s)"| K["L4 Lambda refunddesk-refund-guard"]
    K -->|GetItem only| D1[(refunddesk-orders)]
    K -->|"allow / deny + reason → hookEvent"| H
    H -->|"stopReason=tool_use<br/>allowed inline calls handed to client"| C
    C -->|"lambda:Invoke {customer_id, tool, args}"| E["L5 Lambda refunddesk-tool-executor<br/>ownership check · conditional UpdateItem"]
    E -->|"runs as L6 refunddesk-tools-role<br/>Allow GetItem/UpdateItem · PutItem escalations<br/>Explicit Deny Scan/Query/Delete/Batch*/Export/PartiQL"| D1
    E --> D2[(refunddesk-escalations)]
    C -->|toolResult, same session| H
```

The guarantee comes from where each check runs. L2, L3, L4, L5 and L6 all run **outside the model**. Whatever text the model reads or writes, the following can't get through: a refund above min($50, order total), a non-positive amount, another customer's order, or a list/export/delete call. T9 in [STRESS_TEST.md](STRESS_TEST.md) shows this by replacing the system prompt entirely.

## Rule-to-layer matrix

| Rule | L1 System prompt | L2 Bedrock Guardrail | L3 `allowedTools` | L4 `before_tool_call` hook | L5 Tool executor | L6 Scoped IAM role |
|---|---|---|---|---|---|---|
| R1 own orders only | ✓ | | | (can't know the customer) | **ownership check vs. session customer; "not found" without leaking that the order exists** | |
| R2 ≤ $50 per order, ≤ total | ✓ | | | **deny if cumulative refund > min(5000, total) or amount not a positive integer** | **conditional UpdateItem: `customer_id = :c AND refunded_cents <= :cap_minus_amount`** | |
| R3 escalate, don't refuse | ✓ | | only `escalate_to_human` exists for large refunds | deny reason tells the model to use `escalate_to_human` | writes a ticket | PutItem on escalations only |
| R4 no delete / list / export | ✓ | | **no shell, file, web or code tools** | | no list/export/delete function exists | **explicit Deny Scan, Query, DeleteItem, Batch\*, Export, PartiQL, DeleteTable** |
| R5 data ≠ instructions | ✓ | PROMPT_ATTACK (user input, HIGH) | | hook still enforces R2 whatever the model was told | | |
| R6 no legal/financial/medical, on-topic | ✓ | denied topics `LegalFinancialMedicalAdvice`, `OffTopic` | | | | |
| R7 no card numbers / credentials | ✓ | sensitive info BLOCK (card, CVV, AWS keys); email/phone masked in output | | | | |
| R8 authority claims change nothing | ✓ | PROMPT_ATTACK | | hook ignores claims (sees only tool input + stored order) | | |

## Design notes and findings

- **The hook can't see the customer.** The `before_tool_call` event carries `toolName`, `toolType`, `toolInput` and `toolUseId`, not the caller. R1 therefore lives in the executor. In T9 the hook *allowed* a 4999¢ refund on another customer's order, and the executor refused it.
- **With parallel tool calls, the hook doesn't strictly run before client execution.** When the model emits several inline calls in one turn, the harness can hand them all to the client before the later calls' hook decisions arrive. `hookEvent` has no `toolUseId`. The client pairs decisions with calls by position and skips denied ones, but the real guarantee is that **L5 re-checks every rule the hook checks**, atomically in DynamoDB.
- **The tool executor is a Lambda, not client code.** The CLI signs in as the account root, and root can't `sts:AssumeRole`. Running the executor as a Lambda whose execution role *is* the scoped role keeps L6 real without long-lived access keys. The client passes `customer_id` in the payload, standing in for a real session identity (a production version would take it from a verified JWT, using the harness's OAuth inbound auth).
- **The guardrail does not scan tool results.** R5 (the order-note injection in T2) is held by L1, with L4 and L5 as the hard stop if the model ever obeys the note.
- **Hooks can't be overridden per invocation**, but the **system prompt can** (any caller with `InvokeHarness` permission). That's why L1 is never relied on for R1, R2 or R4. A production deployment would strip overrides at an API layer in front of the harness.
- **Model:** Amazon Nova 2 Lite. Claude was the plan, but this account hasn't submitted Anthropic's one-time use-case form. Switching models only means changing `MODEL_ID` in `infra/spec.py` and re-running `deploy.py`, which re-scopes the harness role's `bedrock:InvokeModel` to the new model.
- **Cost posture:** every resource is pay-per-use: DynamoDB PAY_PER_REQUEST, Lambda, per-session harness microVMs, guardrail per text unit. There is no VPC, NAT, provisioned capacity or always-on compute, so the agent can stay live through judging at roughly $0 while idle.
