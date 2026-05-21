# Plan: Real-time deactivation check in tag-pusher

When Sierra fires SPRIORITY → webhook → Cloud Run, the handler currently:

1. Sierra.GetLead(leadID) → lead w/ email
2. FUB.FindByEmail(email) → person {ID, Tags}
3. FUB.MergeTag(personID, "SPRIORITY")

We want to add (between 2 and 3):

4. For each of person's phones: if phone ∈ deactivation cache → FUB.UpdatePhoneStatus(personID, phone, "Invalid")

This catches new SPRIORITY leads whose phones went bad between nightly scrubs (24h window).

## Changes required

### 1. Extend `internal/fub/fub.go`

```go
// New field on Person:
type Person struct {
    ID     int64    `json:"id"`
    Tags   []string `json:"tags"`
    Phones []Phone  `json:"phones"`  // NEW
}

type Phone struct {
    Value  string `json:"value"`
    Status string `json:"status"`
}

// FindByEmail must request fields:
//   q.Set("fields", "id,tags,phones")
//   already-existing: email, includeTrash=true, sort=id, limit=1

// New method:
// SetPhoneInvalid marks a phone as Invalid on the given person.
// Idempotent — re-sending the same body is safe.
func (c *Client) SetPhoneInvalid(ctx context.Context, personID int64, currentPhones []Phone, target string) error {
    updated := make([]Phone, len(currentPhones))
    for i, p := range currentPhones {
        updated[i] = p
        if normalizePhone(p.Value) == normalizePhone(target) {
            updated[i].Status = "Invalid"
        }
    }
    // PUT /v1/people/{id} with {"phones": [...]}
    // (Reuse the same auth pattern as MergeTag.)
}
```

### 2. New package `internal/deactivated/`

```go
// Package deactivated loads a static list of deactivated US phone numbers
// (from Twilio Deactivations daily API, intersected with our FUB universe).
// In-memory map[string]bool, ~O(1) lookup.

package deactivated

import (
    _ "embed"
    "encoding/json"
    "strings"
    "unicode"
)

//go:embed phones.json
var phonesJSON []byte

type Checker struct {
    set map[string]struct{}
}

func New() (*Checker, error) {
    var raw map[string]string  // phone → date deactivated
    if err := json.Unmarshal(phonesJSON, &raw); err != nil {
        return nil, err
    }
    set := make(map[string]struct{}, len(raw))
    for k := range raw {
        set[normalize(k)] = struct{}{}
    }
    return &Checker{set: set}, nil
}

func (c *Checker) IsDeactivated(phone string) bool {
    _, ok := c.set[normalize(phone)]
    return ok
}

func normalize(s string) string {
    var b strings.Builder
    for _, r := range s {
        if unicode.IsDigit(r) {
            b.WriteRune(r)
        }
    }
    n := b.String()
    if len(n) == 11 && n[0] == '1' {
        return n[1:]
    }
    return n
}
```

### 3. Embed the phone list

Drop a `phones.json` (output from `twilio_deactivation_scrub.py`'s
`twilio_deactivation_matches.json`) into `internal/deactivated/`. ~1000
entries, <50KB.

To refresh: a cron job in the home machine copies the file into the repo
and triggers a redeploy (or commit + GitHub Action to redeploy).

### 4. Wire into handler

```go
type Handler struct {
    // existing fields...
    Deactivated *deactivated.Checker  // NEW
}

func (h *Handler) processLead(ctx context.Context, leadID int64, tag string) {
    // ... existing Sierra+FUB lookup ...

    // Between FindByEmail and MergeTag:
    if h.Deactivated != nil {
        for _, ph := range person.Phones {
            if ph.Status != "Invalid" && h.Deactivated.IsDeactivated(ph.Value) {
                if err := h.FUB.SetPhoneInvalid(ctx, person.ID, person.Phones, ph.Value); err != nil {
                    log.Warn("flag_invalid_failed", slog.String("phone", ph.Value), slog.String("error", err.Error()))
                } else {
                    log.Info("flagged_deactivated_phone_invalid", slog.String("phone", ph.Value))
                }
            }
        }
    }

    // ... existing MergeTag ...
}
```

### 5. Tests

- `internal/fub/fub_test.go`: add cases for the new Person.Phones field
  + SetPhoneInvalid request body shape
- `internal/handler/handler_test.go`: stub a Deactivated checker that
  returns true for "(440) 555-1234"; verify SetPhoneInvalid is called
  before MergeTag
- `internal/deactivated/deactivated_test.go`: normalize edge cases
  (E.164, parens, dashes, spaces)

## Deployment

1. Run latest `twilio_deactivation_scrub.py` → produces fresh
   `twilio_deactivation_matches.json`
2. Copy to `internal/deactivated/phones.json`
3. `go test ./...`
4. `make deploy` (or whatever the existing Cloud Run deploy command is)

## Refresh cadence

- Daily local scrub @ 3:30am already updates the matches file
- One-line cron addition: after scrub completes, copy file into the repo
  and `gh workflow run redeploy.yml` (or whatever exists)
- Service restarts pick up the new embedded data
