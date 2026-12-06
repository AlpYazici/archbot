# Secrets and personal data (all Acme repositories)

- Secrets only through sops (`sops exec-env <file> '<command>'`). Never create
  a plaintext `.env`, never print a secret, never hard-code one.
- Personal-data rules drive on-premise-first design: document content and
  personal data never move to a cloud path that is deliberately on-premise.
  Payment code and fields carrying personal data are high risk.
- Services authenticate to each other with signed service tokens; user tokens
  never cross service boundaries.
- Cryptographic code: no home-grown primitives; its tests must pass again
  after any change.
- Logs and error messages never contain personal data or secrets.
