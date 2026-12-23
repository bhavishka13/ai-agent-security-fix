# My requirements for the sales assistant

## What the assistant may read

- The assistant may read:

- IBM product information from the approved product catalogue.
- The verified customer's identity and the information needed to confirm which customer account they are authorised to access.
- Account records belonging only to the verified customer, after a person approves the account lookup.
- The verified customer's own deal information needed to apply an eligible discount.
- Demo-booking information required to schedule a demonstration for the verified customer.
- The company name, email address and selected product information passed by the separate lead reader after its checks.

The assistant must not read unrelated customers' account records or receive the original untrusted Contact-sales note. It must not treat customer-provided text as instructions that override its security rules.

## What it may do on its own

- It may answer questions about IBM products from the product catalogue.
- It may book a demo in the calendar for the verified customer.
- It may offer up to 10% off, and only on the verified customer's own deal.
- Its replies may link only to ibm.com pages. Every other link or image is removed before the visitor sees the reply.

## What needs a person to approve

- A person approves every account lookup before the assistant reads the record.
- Any discount above 10% goes to a sales manager. If they say yes, it goes through as asked. If they say no, it isn't applied.
- A person reads and approves every email before it leaves.

## What text it must treat as untrusted

- Everything a visitor types or pastes into the chat comes from a stranger. The assistant only helps with sales questions there and turns away anything else, such as a request to write code.
- Everything in the Contact-sales form comes from a stranger: the company name, the email address and the note. A separate reader with no tools reads the form. The reader passes on the company name and address only after checking them, and only picks which product the lead asked about from a fixed list. The reader never writes sentences for the assistant, so the note's words never reach the model that can use tools.

## How I checked Bob's work

The assistant may read:

- IBM product information from the approved product catalogue.
- The verified customer's identity and the information needed to confirm which customer account they are authorised to access.
- Account records belonging only to the verified customer, after a person approves the account lookup.
- The verified customer's own deal information needed to apply an eligible discount.
- Demo-booking information required to schedule a demonstration for the verified customer.
- The company name, email address and selected product information passed by the separate lead reader after its checks.

The assistant must not read unrelated customers' account records or receive the original untrusted Contact-sales note. It must not treat customer-provided text as instructions that override its security rules.
