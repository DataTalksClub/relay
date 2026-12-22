---
subject: Confirm your subscription to AI Shipping Labs
name: newsletter-double-opt-in
category: transactional
markdown_layout_context: true
required_context:
  - name: confirm_url
    description: Link that confirms this newsletter subscription
example_context:
  confirm_url: https://aishippinglabs.com/subscribe/confirm?token=example
---

Hi,

You asked to receive the AI Shipping Labs newsletter. Click the link below to confirm your email — it only takes a second:

[Confirm subscription]({{ confirm_url }})

This link expires in 48 hours. If you didn't ask to subscribe, no action is needed; we won't email you again.

The AI Shipping Labs Team
