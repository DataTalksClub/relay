---
subject: Confirm your email for the Unslop waitlist
name: Unslop waitlist confirmation
category: transactional
required_context:
  - name: confirm_url
    description: Link that verifies this address
example_context:
  confirm_url: https://alexeygrigorev.com/unslop/confirm/?token=example
---

Confirm your email to join the Unslop waitlist.

[Confirm my email]({{ confirm_url }})

Nothing else is sent unless you confirm. If you did not ask for this, ignore this message and nothing will happen. The link expires in 48 hours.

Alexey
