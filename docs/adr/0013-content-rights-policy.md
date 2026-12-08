# 0013. A content rights policy decides what may be done with a document

**Status:** Accepted

The owner approved licence-aware ingestion on 8 December 2026.

**Implementation:** The policy, the arXiv evidence source, the service and the PostgreSQL store are implemented and tested. Nothing enforces them yet: ingestion (M04) must call `ContentRights.authorize` before it downloads or stores a document.

## Context

arXiv's terms forbid storing and serving e-prints unless the copyright holder or the paper's licence allows it, say that full-content harvesting is "not permitted except by special arrangement", and are silent on text and data mining and on training AI models. The search API states no licence. The OAI-PMH interface does, as one `<license>` element for the latest version only, and arXiv says versions can carry different licences and that a version's licence is irrevocable. Metadata is CC0 and may be reused commercially. Other sources will have their own terms. Rights must therefore be decided in one place, for every source, and must not be inferred.

## Decision

Rights are a provider-independent layer in the engine core (`engine/core/rights.py`), fed by evidence from sources.

1. **Evidence.** A source returns `LicenceEvidence` for a document revision: the licence references as sent, a status (known, missing, malformed, conflicting, withdrawn, or about another revision), its provenance and the time it was verified. The arXiv adapter reads OAI-PMH (`arXivRaw`). A missing, empty, repeated or differing element is reported as exactly that.
2. **Policy.** A versioned `RightsPolicy` turns evidence into a `RightsDecision` with a separate answer for each use: download, store, extract, embed, index, quote, redistribute and commercial use. Each answer carries reasons and conditions. The decision also records the normalised licence, the policy version, the verification time, the attribution text and any arrangement.
3. **Deny by default.** Unknown, missing, malformed, conflicting, unrecognised, withdrawn and other-revision evidence allows no use of the content. So does a licence that grants nothing to third parties, including arXiv's default non-exclusive licence. "Private use" and "delete the PDF afterwards" are not treated as permissions.
4. **Source terms are a second layer.** A source's own terms apply on top of a document's licence. arXiv's say that harvesting content needs a special arrangement, so content is denied under every licence until the operator records an arrangement (`RightsPolicy.with_arrangement`). Descriptive metadata (CC0) and the link back to arXiv stay available by default.
5. **Per revision.** A decision is about the revision asked for. A licence verified for the newest revision is never applied to an older one. What was verified for an older revision is kept, because its licence is irrevocable, and is never extended to a revision that was not verified.
6. **Changes are recorded and enforced.** Each re-verification is compared with the stored decision: new, unchanged, widened, narrowed, changed, withdrawn. A narrowing or withdrawal names the downstream actions to undo (stored content, extracted text, embeddings, index entries, quoting, serving). The actions are recorded in the same transaction as the decision, applied by an idempotent sink, and cleared only afterwards. A crash leaves them pending and `finish_pending` completes them.
7. **Failure to verify is not permission.** If the source cannot be asked, the error propagates and the stored decision keeps governing. A decision older than `max_age` (one day by default, matching arXiv's nightly rebuild) is verified again before use.

## Consequences

- With the defaults, arXiv ingestion is limited to metadata and links. Full-text ingestion starts only when the operator records an arrangement with arXiv, and then only for papers whose licence allows each use. Papers under arXiv's default licence are never ingested as content.
- Papers under CC BY, CC BY-SA, CC BY-NC-SA or CC0 can be fully ingested under an arrangement; CC BY-NC-ND papers can be stored but not extracted, embedded or indexed, because whether those are adaptations is unsettled and the policy does not assume. CC BY-NC-SA content is unusable in a deployment that declares commercial use.
- Attribution text is generated for licences that require it and must be shown wherever the content or an excerpt is shown. ShareAlike and NonCommercial conditions are attached to the uses they affect.
- The licence table and its interpretation are data with a version. They are an engineering default, not legal advice, and must be reviewed by whoever is responsible for the deployment. Changing them changes the policy version and makes stored decisions be verified again.
- Metadata under CC0 is retained after a withdrawal, as arXiv keeps withdrawn papers' records; content is not.

## Limits

- arXiv does not state how a withdrawn paper appears in OAI-PMH. Only a record whose header says it is deleted is treated as withdrawn. A withdrawal expressed another way is not detected until the licence evidence changes.
- OAI-PMH gives the licence of the latest version only. Older versions are covered only by what was verified while they were latest.
- Whether a licence change updates the record's datestamp is not stated, so revalidation re-reads records and does not rely on datestamps.
- Not decided here: text and data mining or model training rights, which arXiv does not address. Embeddings and indexes are treated as uses that need the same permissions as extraction.
