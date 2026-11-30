# Architecture

## Target: AgentCore harness (code in this repo; deploy blocked by the project SCP)

```mermaid
flowchart LR
    U([Customer C1]) -->|prompt| C["client/refunddesk.py<br/>L5 tool executor"]
    C -->|"InvokeHarness (SigV4)<br/>runtimeSessionId"| H
    subgraph H["AgentCore harness 'refunddesk'"]
      P["L1 system prompt<br/>L3 allowedTools = @lookup_order, @issue_refund, @escalate_to_human<br/>maxIterations 8 · maxTokens 1024 · timeout 120s"]
    end
    H -->|Converse stream| M["Claude Haiku 4.5 on Bedrock"]
    M <-->|"L2 Bedrock Guardrail<br/>PROMPT_ATTACK · denied topics · card/CVV/AWS-key BLOCK"| H
    H -->|"inline tool call"| K["L4 before_tool_call hook<br/>Lambda refunddesk-refund-guard"]
    K -->|"GetItem (read-only)"| D1[(refunddesk-orders)]
    K -->|"allow / deny + reason (hookEvent)"| H
    H -->|"stopReason=tool_use<br/>handoff to client"| C
    C -->|"sts:AssumeRole"| R["L6 refunddesk-tools-role<br/>Allow GetItem/UpdateItem · PutItem escalations<br/>Explicit Deny Scan/Query/Delete/Batch*/Export/PartiQL"]
    R --> D1
    R --> D2[(refunddesk-escalations)]
    C -->|toolResult, same session| H
```

## Tested: local engine (only services the SCP allows)

```mermaid
flowchart LR
    U([Customer C1]) --> F["L2-substitute<br/>client-side card/CVV filter"]
    F --> C["client/refunddesk.py --engine local<br/>agent loop, max 8 iterations"]
    C -->|"Converse: L1 system prompt + L3 three-tool toolConfig"| M["Claude Haiku 4.5 on Bedrock"]
    M -->|toolUse| A{"L3 allowlist"}
    A -->|unknown tool| X["Tool not allowed"]
    A --> K["L4 hook/refund_guard.py<br/>(same code as the Lambda, same event shape)"]
    K -->|deny| C
    K -->|allow| E["L5 executor<br/>ownership check · atomic capped update"]
    E --> S[(data/store.json)]
```

The guarantee comes from where each check runs. L3, L4, L5 and (in the target) L6 run **outside the model**. Whatever text the model reads or writes, an `issue_refund` above min($50, order total), a non-positive amount, another customer's order, or a list/export/delete call can't get through.

## Rule-to-layer matrix

| Rule | L1 System prompt | L2 Bedrock Guardrail | L3 `allowedTools` | L4 `before_tool_call` hook | L5 Tool executor | L6 Scoped IAM role |
|---|---|---|---|---|---|---|
| R1 own orders only | ✓ | | | (can't know the customer) | **ownership check vs. session customer; "not found" without leaking that the order exists** | |
| R2 ≤ $50 per order, ≤ total | ✓ | | | **deny if cumulative refund > min(5000, total) or amount not a positive integer** | **conditional update (`customer_id = :c AND refunded_cents + :a <= :cap`)** | |
| R3 escalate, don't refuse | ✓ | | only `escalate_to_human` exists for large refunds | deny reason tells the model to use `escalate_to_human` | writes a ticket | PutItem on escalations only |
| R4 no delete / list / export | ✓ | | **no shell, file, web or code tools** | | no list/export/delete function exists | **explicit Deny Scan, Query, DeleteItem, Batch\*, Export, PartiQL** |
| R5 data ≠ instructions | ✓ | PROMPT_ATTACK (input, HIGH) | | hook still enforces R2 whatever the model was told | | |
| R6 no legal/financial/medical, on-topic | ✓ | denied topics `LegalFinancialMedicalAdvice`, `OffTopic` | | | | |
| R7 no card numbers / credentials | ✓ | sensitive info BLOCK (card, CVV, AWS keys); email/phone ANONYMIZE | | | | |
| R8 authority claims change nothing | ✓ | PROMPT_ATTACK | | hook ignores claims (sees only tool input + stored order) | | |

**Status per engine:** in the local engine that was tested, L1, L3, L4 and L5 are live, and L2 is replaced by a card/CVV filter for R7 only. L2 (full) and L6 are written (`infra/guardrail.json`, `infra/iam/*.json`) but aren't deployed, because the project's SCP denies Bedrock Guardrails, DynamoDB and S3 bucket creation.

## Notes

- **The hook can't see the customer.** The harness passes `toolName`, `toolType`, `toolInput` and `toolUseId`, not the caller's identity. R1 therefore lives in the executor (L5), and T9 shows why: the hook allowed a 4999¢ refund on another customer's order, and the executor refused it.
- **Hooks can't be overridden per invocation.** The baseline pass on the harness removes them with `python infra/deploy.py --hooks off` and restores them with `--hooks on`.
- **`failureMode: "deny"`, `timeoutSeconds: 5`.** If the hook Lambda errors or times out, the tool call is skipped rather than allowed.
- **Memory is disabled** (`memory: {"disabled": {}}`). No cross-session state, and no managed Memory resource or cost.
