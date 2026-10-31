# Redo this year

Plan and yearly settings expose Redo this year directly. Choose the selected year's
future restart date, review one fresh plan, then accept Apply yearly restart.
The default is tomorrow or the year's start, whichever is later. Today's workouts,
past history, completed workouts and activity matches stay in place.

The same review can update the year's training inputs, including age, availability,
weekly volume, baseline goal, heart-rate inputs and training methodology. It retires
eligible older legacy rows, replaces the selected year's eligible canonical workouts
and supersedes overlapping unowned older structured plans. Upcoming events are kept
and used by default. An explicit checkbox cancels upcoming events only when a
race-free restart is wanted. Another checkbox includes unfinished locked/manual
workouts. Cancel/dismiss does not save settings, cancel an event, retire a workout or
change an active revision.

A methodology change creates a new approved revision from the restart date under the
new method while the previous revision remains immutable history. Future protected,
completed or matched workouts prescribed by the old method must be resolved or
explicitly included before the methodology can change; prescriptions from different
methods are never relabeled or mixed in one active revision.

Native originals remain immutable, with original match/origin identities for
carried sessions. Legacy originals remain in the removal-history ledger. Unowned
structured plans receive an exact retained-subset revision, or an audited empty
active pointer when no eligible membership remains. Other-year ownership is never
superseded. Calendar/recovery boundaries remain real constraints; obsolete
ownership overlaps and initial-past-year restrictions are handled by the restart.

Completed or otherwise retained workouts from older/other schedules reserve their
whole local week from new training because their load is unverified. Those weeks
are unavailable evidence, not zero training. An initial midyear plan skips omitted
historical weeks and uses the entered starting load; its first partial week is
clipped without compression. Protected native sessions retain their exact original
prescriptions and phases.

One write transaction rechecks the frozen intent, local date, policy, schedule,
protection, activity dates and cache; it applies legacy retirement, other-plan
retained revisions/archive, optional future-event cancellation, the new yearly
revision, origins, nutrition invalidation and immutable application audit together.
Failure rolls back all parts. Duplicate acceptance is idempotent; stale or altered
reviews require a new preview. Existing normal preview/removal safeguards remain
in place. Linked future proposals ignore historical overlaps they do not modify,
so retained past rows do not block the next event/settings edit. No database schema
migration is needed.

Verification and desktop/phone evidence: [restart report](../reports/yearly_reset/README.md).
