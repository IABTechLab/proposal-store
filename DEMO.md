# Demo: a seller's console and a buyer with a Buyer Passport

A publisher (Harbor Street Media) runs the **Proposal Store** and works in its console. A buyer (Volt
Motors) has a **Buyer Passport** and works in Claude Code. The buyer installs nothing: Claude talks
straight to the store.

| Who | Where |
|---|---|
| The publisher's sales and ad ops team | the console, `http://localhost:8401` |
| Volt Motors | Claude Code, signed in at `http://localhost:8600` |

The sign-in is a local stand-in for the registry, for testing only. It asks for no password.

---

## 1. Start

```bash
./run-passport.sh --reset
```

This starts a fresh demo store and the test sign-in, and prints where the console key is and the
`.mcp.json` entry for Claude Code. Settings come from `.env` in the store's folder, if there is one.

## 2. Connect both sides

1. **Seller:** open `http://localhost:8401`, paste the console key and press **Connect**.
2. **Buyer:** open `http://localhost:8600`, pick **Volt Motors** and press **Sign in**. Add the printed
   entry to `.mcp.json` and start Claude Code.

## 3. The demo

| # | Who | Do this | What happens |
|---|---|---|---|
| 1 | Buyer | "What has Harbor Street sent me?" | Volt's own proposals, and nobody else's |
| 2 | Buyer | "Price New car launch at $300,000" | The price by line. Nothing is reserved. |
| 3 | Buyer | "Ask for 5% off the CTV rate" | The seller's rules answer with version 2, or a final no |
| 4 | Buyer | "Hold it for me", then "Release it" | The units are held, then free again |
| 5 | Buyer | "Accept it at $300,000, March 1 to 28, 2027" | Claude gives you a link. Nothing is booked until you approve it there. |
| 6 | Seller | **Execute → Approvals** → **Approve** | It books. Orders over $250,000 wait for the seller. |
| 7 | Buyer | "Is it booked?" | The status, with a deal id for each line that runs through a DSP |
| 8 | Seller | Open the proposal → **Change order**, lower the CTV units → **Send to buyer** | *Waiting for the buyer*. Nothing has changed yet. |
| 9 | Buyer | "Did the seller ask for anything?", then "Agree" | The order changes and becomes the next version, with both sides' agreement on it |
| 10 | Buyer | "Send this creative for the display line", with a URL | It goes to the seller for review |
| 11 | Buyer | "Ask for a custom proposal: video and CTV, about $80,000" | It appears in the seller's **Distribute → Requests** |

Then sign in at `http://localhost:8600` as someone else and ask again:

- **Meridian Media Group for Atlas Air** sees Atlas Air's proposals, and none of Volt's.
- **Agency Alpha for Volt Motors**, not confirmed by its client, sees list prices and can't buy.
- **Small Agency**, which the seller has never met, is told to ask for access.

### Optional: book in two ad servers

Do this before step 5, so the booking splits across two systems.

| # | Tab | Do this | You should see |
|---|---|---|---|
| a | Store | **Settings** (top right) → **+ New** → **Google Ad Manager**, network code `1234` → **Save** | It is listed as Sandbox |
| b | Store | **+ New** → **FreeWheel**, network id `42` → **Save**, then **Test** | It connects to its sandbox |
| c | Store | **Execute** → **Workflow** → **+ New** → **Google Ad Manager** | It is a step, and books every channel |
| d | Store | **+ New** → **FreeWheel**, and set its **Orders** to Video and CTV | Video and CTV now book in FreeWheel |
| e | Store | Steps 5 to 7, then open the proposal | **Booked in** shows Google Ad Manager with its order for the display and out-of-home lines, and FreeWheel with a programmatic deal for the CTV line |

Each line goes to the system for its channel, and its delivery and targeting go back there.
Creative goes to GAM; a FreeWheel deal's creative comes through the buyer's DSP. Operative and
OpenDirect OMS are set up the same way. Saving
a second ad server for a channel one already books is refused. One that has booked can be turned off,
but not removed.

## 4. Optional: an SSP reports back

PubMatic is a demand route and has no browser app; an SSP integration calls the store directly.
Start the plain demo store with
`./run.sh --reset`, then in another terminal:

```bash
cd proposal-store
export ROUTE_KEY=$(uv run proposal-store create-key route route_pubmatic --db demo.db)
REF=$(curl -s localhost:8400/op/v1/proposals -H "authorization: Bearer $ROUTE_KEY" \
      | python3 -c "import json,sys;print(json.load(sys.stdin)['proposals'][0]['proposal_id'])")
curl -s -X POST localhost:8400/op/v1/routes/reports -H "authorization: Bearer $ROUTE_KEY" \
  -H 'content-type: application/json' -d '{"reports":[{"type":"decision","proposal_ref":"'$REF'",
  "decision":"accepted","commitment":{"amount":60000,"flight_start":"2026-12-01",
  "flight_end":"2026-12-31","idempotency_key":"pubmatic-1","line_item_ids":["hs-display","hs-video"]}}]}'
DEAL=$(curl -s localhost:8400/op/v1/proposals/$REF/status -H "authorization: Bearer $ROUTE_KEY" \
       | python3 -c "import json,sys;print(json.load(sys.stdin)['booking']['lines'][0]['deal_id'])")
curl -s -X POST localhost:8400/op/v1/routes/reports -H "authorization: Bearer $ROUTE_KEY" \
  -H 'content-type: application/json' -d '{"reports":[{"type":"win_loss","deal_id":"'$DEAL'",
  "period_start":"2026-12-01","period_end":"2026-12-07","bids":1200,"wins":420,
  "spend":9840,"loss_reasons":{"outbid":600,"below_floor":180}}]}'
```

In the store console, open the PubMatic proposal. Its **Report** step reads *Auction …: 1,200 bids ·
420 won (35%) · lost mostly to outbid*. Accepting CTV as well would be refused: Agency Alpha's
deals already took most of it.

## 5. Reset

Press Ctrl+C, then run `run-passport.sh --reset` for a fresh store.

