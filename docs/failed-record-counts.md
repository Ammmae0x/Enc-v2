# Failed-job counts distinguish records from eligible replay

![Before and after synthetic count fixture](assets/failed-record-counts.svg)

The Telegram Failed Jobs heading used the **retryable transient snapshot** count as the count of all transient records. A transient failure without a queue snapshot still existed but disappeared from the category total. The displayed category counts did not reconcile with the stored inventory.

The synthetic fixture has three records: one eligible transient, one transient without its snapshot, and one permanent source-access-blocked record. The old actual renderer displayed 3 recorded, transient 1, permanent 1. The corrected renderer displays 3 recorded, transient 2, permanent 1, with a distinct eligibility line (1 of 2). The Retry Transient (1) control stays unchanged. The actual predicate and renderer were AST-isolated locally, before/after reproduced and checked, Python syntax passed. The real-module regression also checks that all three records remain unchanged.

No retry-policy, source authorization, clear, queue, durability, preset or deployment change. The eligibility line is included in the existing message-size budget.