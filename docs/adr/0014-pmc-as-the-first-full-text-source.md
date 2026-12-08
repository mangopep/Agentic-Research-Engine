# 0014. PubMed Central Open Access as the first full-text source

**Status:** Accepted

**Implementation:** The PMC adapter, its rights terms and the ingestion path are implemented and tested, including a live run against the real dataset. The domain limit below is a product decision for the owner.

## Context

arXiv does not allow its content to be harvested without a special arrangement, so arXiv cannot be the first automatically populated full-text source. The rights policy ([0013](0013-content-rights-policy.md)) must not be weakened to get around that. A source is wanted that allows automated acquisition of full text under licences that permit extraction, embedding, indexing and quoting, with a licence stated for each document.

Metadata discovery and full-text acquisition are different rights and are judged separately. Sources were assessed on 8 December 2026 from their own official pages and, for PMC, from live requests to the bucket. Where a page could not be read, the entry says so.

## Options

| | Metadata for discovery | Full text for automated use | Licence per document | Automation allowed | Limits and cost | Coverage | Integration |
|---|---|---|---|---|---|---|---|
| **PMC Open Access (AWS Open Data)** | Yes | **Yes, provided for text mining** under each article's licence; commercial-use subset is CC0, CC BY, CC BY-SA, CC BY-ND | **Yes**, `license_code` in each version's JSON, verified live | Yes: anonymous S3, a daily inventory, per-object MD5. Website scraping is prohibited | No limit stated for S3; NCBI asks for at most 3 requests a second on its services. Free | Millions of articles; biomedical and life sciences only | One adapter, anonymous HTTPS |
| Europe PMC | Yes (page 403 to the tool) | Open Access subset "available for automated, bulk download" via REST and FTP | Per article, "refer to the license statement in each article" | Bulk download stated | API pages unreadable: limits, cost and field names unverified | Life sciences, includes a preprint subset | Same domain as PMC; would add a second adapter for no new coverage |
| OpenAlex | **Yes, CC0**, commercial use stated | Metered content API, about $0.01 per PDF; "the PDFs retain their original copyright. OpenAlex does not grant any additional rights" | In `locations[].license`, can be null or the catch-all `other-oa` | Allowed with a key; bulk is paid | $1 a day on the free key; bulk sync from $5,000 a year | About 322 million works; domain split not stated | Good for discovery and for finding licences; not a rights grant for full text |
| RFC Editor | Yes | Official rsync of text, PDF and JSON | Human-readable only; IETF Trust Legal Provisions | Bulk rsync stated | None stated | About 9,000 documents, standards only | Licence allows copying in full and unmodified, and attributed unmodified portions; **modification outside the IETF process is not licensed** and text and data mining and AI are not mentioned, so extraction and embedding need legal review |
| CORE | Not verified | Not verified | Not verified | Not verified | Not verified | Not verified | Every CORE page returned HTTP 403 to the tool: nothing is claimed |
| arXiv | Yes, CC0 | Only by special arrangement, or its bulk channel on Amazon S3 | Only in OAI-PMH, latest version only; default licence grants third parties nothing | Not for content | Requester-pays S3 (a cost) | Computer science, physics, mathematics | Implemented, gated by rights, content denied by default |

## Decision

PMC Open Access is the first full-text source, behind the existing source and rights contracts. No second adapter is built now.

- It is the only assessed source that is provided for text mining, states each article's licence in a machine-readable record per version, supports anonymous automated access, publishes a daily inventory for detecting removals, and gives an integrity checksum for every object.
- The rights policy still decides. Only articles whose licence grants the uses are ingested as content: CC0, CC BY, CC BY-SA, CC BY-NC and CC BY-NC-SA (commercial use only where the licence allows it). CC BY-ND and CC BY-NC-ND articles are stored unchanged but not extracted, embedded or indexed. Author manuscripts marked for text mining are extracted only. Articles with no stated licence, a retraction or an unknown code keep metadata and a link and nothing more.
- OpenAlex is the recommended source for metadata discovery across all domains, and for finding where an open copy and its licence are. Its full text is not used.
- The dataset's terms are kept with every decision: acknowledge NLM as the source clearly, do not use the PMC name mark or logo or imply endorsement, redistribute only data licensed for it, and keep redistributed data current.

## Consequences

- **The knowledge base is biomedical and life-sciences literature.** PMC does not cover computer science or AI papers. If the product must serve those fields from day one, the choices are: obtain an arrangement with arXiv, which the policy already supports; use arXiv's own bulk channel on Amazon S3, which is requester-pays and so a paid resource that needs the owner's approval, and which would still be limited by each paper's licence; or take open-access full text of computer science from a source not assessed here. None of these is done.
- Removals are not announced: a version leaves the bucket silently. The inventory is the only supported way to see it, and the adapter reports a version it can no longer read as withdrawn when rights are checked again. The scheduled revalidation (M05) must run at least daily.
- A scan of `metadata/` is in key order and resumable, bounded per run. The first full pass over about eight million versions takes many runs. A faster incremental path that reads the daily inventory is a later optimisation, measured before it is built.
- Licence codes carry no version, so grants for PMC are written without one. The terms that matter here do not differ between versions of the Creative Commons licences.
- Europe PMC and CORE are not ruled out: their pages could not be read. They can be added behind the same contracts if a requirement appears.
