# meshtop — invariant dispositions

An **invariant finding** is one that says a safety property of the bridge is broken or
unguarded. For meshtop these are:

1. **Transmission** happens only when explicitly configured, never from a remote peer's
   choice of destination, and a failed send is never reported as sent.
2. **Location**: only a fresh, valid fix from the local node reaches GPS outputs or a beacon.
3. **Exposure**: listeners default to loopback, broker connections are opt-in, and message
   text / secrets are not logged.

Such a finding is not closed by "fixed" on a fix agent's word. Valid dispositions:

- `fixed + test`: the fix commit adds or changes a test that fails (RED) on the unfixed code
  and passes (GREEN) on the fix; name the test and the fault probe used.
- `verified independently`: a reviewer other than the fix agent re-read the changed code and
  the test and confirms the property.
- `deferred: <issue number or reason>`: an explicit, linked deferral.

Never drop an invariant finding silently.
