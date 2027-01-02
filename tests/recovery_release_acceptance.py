#!/usr/bin/env python3
"""Recovery acceptance on a frozen release candidate (REC-01/02, OPS-01 subsets).

Runs ON a disposable acceptance host and reuses release_acceptance.Recorder, so
every command, exit and private log is captured exactly as the runtime milestone
captured them. Browser steps live in recovery-release-acceptance.mjs.

`--baseline` is the prepared runtime stage of the candidate under drill: its
`candidate.json` names the release, and its `expected-ledgers.json`,
`install.sh`, `frozen-deploy-hashes.json` and `pinned-prod.yml` are what the
drill installs and asserts against. It was hard-wired to the v0.6.4 stage, which
is now only the DEFAULT, so a v0.6.5 drill passes
`--baseline /root/vidra-v065-runtime`. Pass the same value to the browser half
via VIDRA_BASELINE.

The source actions behave exactly as they did for v0.6.4 when every flag is
defaulted. `restore` does NOT: it now requires the backup and source-loss
records it consumes to name the release they were taken on, and the archived
v0.6.4 results predate that stamping. Restoring from them means re-running the
source actions on this harness — deliberate, since the v0.6.4 drill is closed.

Boundaries this module holds by construction:
  * source actions stop and start services but never remove a volume, image,
    container or evidence directory;
  * `restore` runs only on a host with no deployment tree and no containers, so
    restoring over the original destination can never pass as replacement-host
    proof;
  * recovery durations are MEASUREMENTS. No RPO/RTO objective has been approved
    for this candidate, so none is asserted;
  * the catalogue a drill compares is a function of the CANDIDATE's own frozen
    schema version, and a candidate newer than the catalogue's audit is REFUSED
    rather than certified against tables nobody has classified.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tarfile
import time
import urllib.error
import urllib.request

import release_acceptance as runtime
from blank_server_smoke import require, sha, validate_candidate
from runtime_smoke import check_ledger

DEFAULT_BASELINE = Path('/root/vidra-v064-runtime')
INSTALL = runtime.INSTALL
CONFIG_MEMBERS = {'env/production.env', 'deploy/Caddyfile.local'}
FAULT_SERVICES = ('postgres', 'redis', 'search')

# --- the catalogue a drill proves the restored/rebooted database still holds ---
#
# Each entry is `table: (core schema version that CREATED it, volatile columns)`.
#
# A fingerprint is `count(*)` plus an order-independent md5 over the rows'
# `to_jsonb` MINUS the volatile keys. Deleting keys from the whole row — rather
# than SELECTing a hand-written column list — is what keeps the assertion
# fail-closed: every column NOBODY excluded stays in the hash, so a restore that
# drops one is caught, and a column a later migration adds is covered the day it
# lands. Naming a column here is therefore a WRITTEN DECISION that a background
# worker rewrites it, and that comparing it would fail a drill between backup
# time and post-restore time for a reason that predicts nothing.
#
# The version is what makes the catalogue a function of the CANDIDATE rather
# than of the host (`catalogue_for`): the same two harness files drill a v0.6.x
# stage that has none of the 0147-0150 tables and a v0.7.5 stage that must have
# all of them. Fingerprinting "whatever tables happen to exist" would pass a
# restore that lost every one of them, which is exactly what used to happen.
PRE_EXISTING = 0  # in every candidate this harness can drill (v0.6.4, the oldest, is core schema 146)
CATALOGUE = {
    # The catalogue #187 fingerprinted across a host reboot, plus the two tables
    # that hold the sealed TOTP fixture: a restore that loses them passes every
    # other check while silently stripping every account's second factor. Whole
    # rows — the drill fixture is quiesced and nothing rewrites these unattended.
    'users': (PRE_EXISTING, ()),
    'channels': (PRE_EXISTING, ()),
    'videos': (PRE_EXISTING, ()),
    'comments': (PRE_EXISTING, ()),
    'playlists': (PRE_EXISTING, ()),
    'playlist_items': (PRE_EXISTING, ()),
    'channel_follows': (PRE_EXISTING, ()),
    'video_ratings': (PRE_EXISTING, ()),
    'video_tags': (PRE_EXISTING, ()),
    'video_chapters': (PRE_EXISTING, ()),
    'streaming_playlists': (PRE_EXISTING, ()),
    'video_files': (PRE_EXISTING, ()),
    'captions': (PRE_EXISTING, ()),
    'user_mfa': (PRE_EXISTING, ()),
    'mfa_recovery_codes': (PRE_EXISTING, ()),
    # 0035 predates the audit floor. Losing these rows rotates imported actors
    # on first use; preserve their public identity and classify the private PEM.
    'account_actor_keys': (PRE_EXISTING, ()),
    'channel_actor_keys': (PRE_EXISTING, ()),
    # 0147. Comments this instance's own users authored on REMOTE videos. The
    # home instance hosts them, so a lost row is a user's content gone — there
    # is no origin to re-fetch it from. The four federation columns are mirrored
    # onto the row from the delivery queue by
    # SetAuthoredRemoteCommentDeliveryState, which DrainDeliveries calls on every
    # attempt: a replacement host re-drains against origins it may not reach, so
    # a pending row can legitimately be 'failed' with a higher attempts count by
    # the time the restored catalogue is read.
    'authored_remote_comments': (147, ('delivery_state', 'last_error', 'attempts', 'updated_at')),
    # 0148. The singleton desired-node-configuration document: operator intent.
    # The only writer of a hashed column is an admin save
    # (UpdateIPFSControlConfig moves config, revision, policy_active, updated_by
    # and updated_at in one statement); no tick touches it, because the managed
    # worker's Tick returns before Config() whenever IPFS_MANAGER_SOCKET is
    # unset. So the row is compared whole.
    #
    # The row IS created lazily, and NOT only by an admin: every playback
    # session for a public, published, non-DRM video calls DemandPublicVideo
    # (httpapi/playback_session.go), which calls Config() BEFORE it checks
    # policy_active/enabled/demand_pin (ipfsmirror/admission.go), and Config()
    # inserts defaults when it finds no row (ipfscontrol/service.go) — managed
    # IPFS off or on. So the trigger is "someone watched a video", not "the
    # drill touched managed IPFS". `EnsureIPFSControlConfig`'s conflict branch
    # is `DO UPDATE SET singleton = true`, which moves no hashed column, so a
    # second playback cannot change the fingerprint; only 0 rows -> 1 row can.
    #
    # That is not a false-failure hazard here, because every comparison in both
    # harnesses is bracketed by fingerprints taken with no playback between
    # them: `backup` brackets only deploy/backup.sh (and any write that did land
    # is already refused by name, "writes landed during the backup"); `fault`
    # probes only /readyz and the list and search endpoints; `restore` snapshots
    # immediately after deploy.sh and the /readyz wait, whose probes are
    # /readyz, the frontend root and the edge /healthz, and before the browser
    # half runs at all; the migration drill's restart pair brackets a reboot. A
    # difference here therefore means a video really was played across the
    # comparison — worth reporting, not noise — and the operator needs this
    # comment to read it as that rather than as a lost row.
    'ipfs_control_config': (148, ()),
    # 0148. Requested apply/restart operations. Who asked for what, against which
    # config revision and when, is durable — HTTP-retry idempotency depends on
    # the row surviving — but the five state-machine columns are rewritten by the
    # leader's ObserveIPFSControlOperation on every tick that finds work.
    'ipfs_control_operations': (148, ('state', 'last_error_code', 'attempts',
                                      'next_attempt_at', 'updated_at')),
    # 0149, extended by 0150. Pure admission accounting plus a maintenance lease:
    # admission UPDATEs the byte and claim counters, the cleanup sweep takes and
    # releases the lease and pushes measure_after to now(). No column here is
    # content, so the fingerprint asserts only the singleton row 0150 seeds —
    # that it is there, and that there is exactly one. The table going missing
    # altogether is still caught, by name, before any fingerprint is taken.
    'ipfs_capacity': (149, ('reserved_bytes', 'active_claims', 'measure_after', 'cleanup_pending',
                            'maintenance_token', 'maintenance_until', 'maintenance_host_sequence',
                            'maintenance_config_revision')),
    # 0150. A queue, but every row is a durable obligation: a CID copied into the
    # node that must still be unpinned. Losing one leaks that storage for good,
    # so rows are compared whole. Rows are only inserted (RecordIPFSReturnedCopy)
    # and deleted (FinishIPFSCopyCleanup), never rewritten in place, so a
    # quiesced fixture cannot drift here.
    'ipfs_copy_cleanup': (150, ()),
    # 0151. The single-row outbound-mail document an admin saves. Operator intent,
    # written only by an admin PUT/DELETE, so the row is compared whole —
    # transport, from_address, settings and every other column — EXCEPT the
    # credential, which is in SEALED below and never read, hashed or compared.
    'mail_config': (151, ()),
    # 0155. The staff member, reason and time explaining an account ban.
    'user_bans': (155, ()),
    # 0157. Outstanding mail obligations must survive. The drain leases/retries
    # rows, so omit its clocks; delivery deletes rows, requiring a quiescent
    # mail outbox across the comparison (as with ipfs_copy_cleanup above).
    'notification_emails': (157, ('attempts', 'next_attempt_at')),
    # 0162-0165. Private-feed authorization, report conversations and ownership
    # offers/history are user intent, changed only by foreground requests.
    'user_feed_tokens': (162, ()),
    'report_messages': (163, ()),
    'video_ownership_changes': (165, ()),
    # 0166. Instance identity and federation relationships. Losing the signing
    # key changes the actor's identity; the secret itself is in SEALED below.
    'instance_actor_keys': (166, ()),
    'instance_followers': (166, ()),
    'instance_following': (166, ()),
    # These cooldowns deliberately outlive Follow/Undo and actor-cache eviction:
    # restoring without them resets the anti-amplification budget, so retain
    # their rows/timestamps, rather than calling them disposable cache state.
    'instance_follower_backfills': (166, ()),
    'channel_follower_backfills': (169, ()),
    # 0167. Also a durable move obligation. The worker advances state/touched_at;
    # origin, target and claimed_at carry the request and its cooldown.
    'remote_actor_moves': (167, ('state', 'touched_at')),
    # 0171-0173. Admin quota overrides, moderation policy and viewer preferences.
    'user_daily_quotas': (171, ()),
    'watched_word_lists': (172, ()),
    'user_content_prefs': (173, ()),
    # 0174. Aggregated viewing history cannot be rebuilt from another source.
    # Playback/pruning are real writes: quiesce them across the comparison.
    'video_playback_days': (174, ()),
    'video_playback_dims': (174, ()),
    # 0175. Lockout budgets, remembered devices and email preferences/clocks:
    # losing them resets security decisions. Sign-ins and admin actions write
    # these. From 0222 the hourly clean-up also deletes a deleted account's
    # throttles and devices, so hold it still during the comparison.
    'login_throttles': (175, ()),
    'user_known_devices': (175, ()),
    'user_security_prefs': (175, ()),
    # 0176. Subscription intent and exceptions are durable. RecordBlocklistSyncResult
    # changes only the validator, attempt/result clocks and counts below.
    'blocklist_subscriptions': (176, ('etag', 'last_attempt_at', 'last_synced_at', 'last_status',
                                      'last_error', 'last_added', 'last_removed', 'entry_count')),
    'blocklist_allowlist': (176, ()),
    # 0177-0179. Tags are moderation snapshots; both kinds of votes are the
    # authoritative rows for counts or a user's remote rating/Undo.
    'comment_automatic_tags': (177, ()),
    'remote_video_ratings': (178, ()),
    'remote_video_user_ratings': (179, ()),
    # 0180. Header rows have no worker state columns. Target identities are
    # durable obligations; the drain rewrites all five progress/retry columns.
    # Finished-job retention deletes rows, so keep those fixtures within the
    # retention window while comparing, rather than ignoring a lost import.
    'peertube_follow_imports': (180, ()),
    'peertube_follow_import_targets': (180, ('state', 'attempts', 'next_attempt_at',
                                           'last_error', 'updated_at')),
    # 0182. Admin login-provider policy, with the write-only secret classified
    # below. Includes disabled rows: they suppress environment fallback too.
    'oidc_providers': (182, ()),
    # 0184-0185. Source epoch/CAS history, recovery controls and exact immutable
    # dirty identities must survive together. Quiesce catalog workers and
    # controls across comparisons; none of their authority is disposable.
    'search_catalog_epochs': (184, ()),
    'search_catalog_state': (184, ()),
    'search_catalog_dirty': (184, ()),
    # 0186. The retained verified FULL proof and frozen pending wire requests.
    # Losing pages can silently change what a restored sender delivers.
    'search_catalog_snapshots': (186, ()),
    'search_catalog_pages': (186, ()),
    # 0189. What each account holder accepted (terms, privacy policy, age
    # attestation), in which version and when. Append-only evidence — a trigger
    # refuses UPDATE — so nothing rewrites a row between backup and restore:
    # whole rows. Losing them loses the record of consent itself.
    'user_consents': (189, ()),
    # 0190. The queue of remote outboxes to read after an accepted Follow. NOT a
    # rebuildable queue: a remote server pushes only what it publishes AFTER the
    # follow, so a lost pending row is a followed actor's back catalogue never
    # fetched, and the row's updated_at is also the re-queue cooldown
    # (EnqueueOutboxCrawl). The federation worker rewrites state, attempts,
    # next_attempt_at (the lease), last_error and updated_at on every claim and
    # settle, so those are volatile, as for peertube_follow_import_targets;
    # actor_url and queued_at are what a restore must reproduce.
    'federation_outbox_crawls': (190, ('state', 'attempts', 'next_attempt_at',
                                       'last_error', 'updated_at')),
    # A restore must preserve the legal text, its public address, menu and edit revision.
    'site_pages': (191, ()),
    'retained_upload_recoveries': (195, ()),
    # 0198. The only proof an account was closed BY ITS OWNER, and so may be
    # reopened by its owner. Losing a row locks that owner out until an admin
    # acts; a row a restore invented would let a suspended account back in.
    'user_self_deactivations': (198, ()),
    # 0200. The verified-IPFS ledger: which roots the reference node holds and
    # which bucket objects the origin may serve for them. A deleted video's pin
    # row is what the withdrawal sweep finds its blocks by, so a lost row is
    # blocks nobody removes. Whole rows, counters included (the daily ceiling
    # must survive a restore): only the enroller and the origin write these, and
    # neither is a service of the compose stack this release ships. Quiesce both
    # across the comparison on a host that runs them.
    'ipfs_reference_pins': (200, ()),
    'ipfs_reference_objects': (200, ()),
    'ipfs_reference_budget_days': (200, ()),
    # 0201. The hold-back clock, owned by a trigger on videos: it moves only
    # when a video's privacy or state does. Workers change state unattended (a
    # finished transcode, a scheduled publish), so hold videos still across the
    # comparison. A lost row is a public video that is never offered for
    # enrolment until it changes again.
    'video_public_since': (201, ()),
    # 0206. The enroller's fencing token, one row. Only a new lock holder bumps
    # it, so it is still while no enroller runs (see 0200 above).
    'ipfs_reference_enroll_epoch': (206, ()),
    # 0207. Restoring the enrollment archive alone loses messages received
    # since enrollment. Compare both encrypted payloads with writers quiet.
    'e2ee_recovery': (207, ()),
    'e2ee_recovery_items': (207, ()),
    # 0216. Who chose to leave a group. A lost row lets the others put that
    # person back in; only the leave request writes it.
    'conversation_departures': (216, ()),
    # 0218, 0221. Warnings, suspensions, bans and staff notes. Losing a row ends
    # a suspension early or loses the record of a ban, and sent_at decides whether
    # its subject may read a note. The expiry worker rewrites only lifted_at, when
    # a suspension runs out; when that suspension hid content it also reopens the
    # users row, so keep suspensions from expiring during the comparison.
    'account_sanctions': (218, ('lifted_at',)),
    # 0220. What the account holder wrote and what staff answered.
    'account_appeals': (220, ()),
    # 0222. Which accounts were used from the same device or network. A banned
    # account can no longer sign in, so its address rows cannot be recorded again.
    # Signing in or refreshing a session moves last_seen_at, and the hourly
    # clean-up adds and deletes rows, so hold both still during the comparison.
    'account_fingerprints': (222, ()),
    # 0223. Staff decisions on whether two accounts are one person.
    'account_link_reviews': (223, ()),
    # 0224. What each account was reported for. A row outlives its report once the
    # reported content is deleted, and then exists nowhere else. The hourly
    # clean-up deletes rows and forgets who reported after 90 days, so hold it
    # still during the comparison.
    'account_report_records': (224, ()),
}

# BYTEA is hex-encoded by to_jsonb. Aggregating a 512MiB frozen snapshot can
# therefore exceed PostgreSQL's 1GiB text limit. Hash each COMPLETE row first,
# then aggregate its bounded digest; no payload or column is omitted.
DIGEST_ROW_TABLES = {'search_catalog_snapshots', 'search_catalog_pages',
                     'e2ee_recovery', 'e2ee_recovery_items'}

# Columns holding a credential sealed under the MFA KEK chain (mail/OIDC) or
# FEDERATION_KEY_KEK (actor keys in production), as
# `table: (column, ...)`. A drill must prove a restore kept the credential
# SEALED, and must never return its value. So each is deleted from the row's jsonb like a
# volatile column and replaced by its CLASS — 'none' (empty: 0151 allows that
# for a transport that needs no credential), 'sealed' (`enc:`-prefixed, the
# internal/secretbox envelope) or 'UNSEALED' (anything else) — which the
# fingerprint then compares; and `fingerprint` separately REFUSES any UNSEALED
# row by table and column name, never by value. Whether the sealed value still
# DECRYPTS under the restored KEKs is the browser half's verify-restore check
# (mail-config and OIDC-provider secret_status), because only the api holds
# the key. Actor sealing is checked here; no live federation signing
# proof is claimed by this harness.
SEALED = {
    'mail_config': ('secret',),
    'account_actor_keys': ('private_key_pem',),
    'channel_actor_keys': ('private_key_pem',),
    'instance_actor_keys': ('private_key_pem',),
    'oidc_providers': ('client_secret',),
}
# An existing imported account/channel key row must contain an envelope, not
# an empty credential. Mail/OIDC retain their optional-empty credential policy.
REQUIRED_SEALED = {'account_actor_keys', 'channel_actor_keys'}

# Tables a migration creates that the drill deliberately does NOT fingerprint,
# as `table: (core schema version that created it, why)`. It exists so
# that "pure ephemeral state, nothing worth asserting" is a diff-visible
# decision with a reason attached, never a silent omission.
EXCLUDED_TABLES = {
    'trending_videos': (212, 'derived feed order, rewritten every few minutes by a leader-gated '
                             'worker and empty on smaller instances; losing it costs one refresh'),
    'popular_videos': (213, 'derived feed order, on the same terms as trending_videos'),
}

# What "audited" means: one line per core schema version from the floor upward,
# naming the tables that version's migration CREATEs (an empty tuple when it
# creates none), read out of vidra-core's `migrations/<version>_*.up.sql` at the
# newest audited core revision (66d20920, schema 0186). The ceiling is DERIVED from this map, so the
# audit cannot be advanced by editing a number — landing a release with a newer
# schema forces a new line here (the rot guard in the test module fails until it
# exists), and every table on that line must then land in CATALOGUE or in
# EXCLUDED_TABLES with a reason. The floor is where the audit starts: the fifteen
# tables above were curated by hand for the #187 reboot catalogue and the v0.6.4
# MFA drill and predate any inventory.
CATALOGUE_AUDIT_FLOOR = 147
TABLES_ADDED = {
    147: ('authored_remote_comments',),
    148: ('ipfs_control_config', 'ipfs_control_operations'),
    149: ('ipfs_capacity',),
    150: ('ipfs_copy_cleanup',),
    151: ('mail_config',),
    152: (),
    153: (),
    154: (),
    155: ('user_bans',),
    156: (),
    157: ('notification_emails',),
    158: (),
    159: (),
    160: (),
    161: (),
    162: ('user_feed_tokens',),
    163: ('report_messages',),
    164: (),
    165: ('video_ownership_changes',),
    166: ('instance_actor_keys', 'instance_followers', 'instance_following', 'instance_follower_backfills'),
    167: ('remote_actor_moves',),
    168: (),
    169: ('channel_follower_backfills',),
    170: (),
    171: ('user_daily_quotas',),
    172: ('watched_word_lists',),
    173: ('user_content_prefs',),
    174: ('video_playback_days', 'video_playback_dims'),
    175: ('login_throttles', 'user_known_devices', 'user_security_prefs'),
    176: ('blocklist_subscriptions', 'blocklist_allowlist'),
    177: ('comment_automatic_tags',),
    178: ('remote_video_ratings',),
    179: ('remote_video_user_ratings',),
    180: ('peertube_follow_imports', 'peertube_follow_import_targets'),
    181: (),
    182: ('oidc_providers',),
    # 0183 at core 55d380d7 creates a helper function and repairs cached inbox
    # values; it creates no tables. This records SQL review, not a recovery drill.
    183: (),
    184: ('search_catalog_epochs', 'search_catalog_state', 'search_catalog_dirty'),
    185: (),  # Adds original source CAS predecessor, fresh-full threshold and blocker code.
    186: ('search_catalog_snapshots', 'search_catalog_pages'),
    187: (),  # Transactional dirty function and 24 statement triggers; checked separately.
    188: (),  # Whole state retains last_error_id; require its paired/nonzero CHECKs too.
    # 0189 at core 5b7c22aa creates user_consents (with an append-only trigger
    # function) and adds nullable consent_* columns to registration_requests.
    # This records SQL review, not a recovery drill.
    189: ('user_consents',),
    # 0190 creates federation_outbox_crawls (plus a partial index on pending
    # rows). This records SQL and core-query review, not a recovery drill.
    190: ('federation_outbox_crawls',),
    191: ('site_pages',),
    192: (),  # Adds a source publication timestamp to the fingerprinted videos row.
    193: (),  # Indexes publication order on videos.
    194: (),  # Defines the IPFS reference eligibility view over existing tables.
    195: ('retained_upload_recoveries',),  # Retained original, creator, visibility and rescan outcome.
    196: (),  # Changes the purpose and filename checks on existing upload sessions.
    197: (),  # Adds an ordering flag and a pending-row index to the existing search outbox.
    # 0198-0206 read at core 6fe8e233 (v0.7.46). This records SQL review, not a
    # recovery drill.
    198: ('user_self_deactivations',),
    199: (),  # Widens the QoE delivery-source CHECK with 'ipfs-verified'.
    200: ('ipfs_reference_pins', 'ipfs_reference_objects', 'ipfs_reference_budget_days'),
    201: ('video_public_since',),  # Plus its backfill and the trigger on videos that owns it.
    202: (),  # Lets a ledger object carry no content hash.
    203: (),  # Creates the NOLOGIN group role for the reference origin and its grants.
    204: (),  # Adds the origin's add-only budget function and narrows the 0203 grants.
    205: (),  # Widens the process-heartbeat role CHECK with 'ipfs-reference-enroll'.
    206: ('ipfs_reference_enroll_epoch',),
    # 0207-0208 reviewed at core 29e923fd (v0.7.51).
    207: ('e2ee_recovery', 'e2ee_recovery_items'),
    208: (),  # Adds s3_upload_id and s3_checksum to existing upload_sessions.
    # 0209-0213 reviewed at core 6c77bc42 (v0.7.59).
    209: (),  # Indexes for the signed-in feed.
    210: (),  # Index for the channel page listing.
    211: (),  # Trigram indexes for local search.
    212: ('trending_videos',),
    213: ('popular_videos',),
    # 0214-0221 reviewed at core 80aade0a (v0.7.60). This records SQL and
    # core-query review, not a recovery drill.
    214: (),  # Adds last_read_at to conversation_participants and backfills encrypted ones.
    215: (),  # Adds group kind, title, creator and joined_at to existing conversation tables.
    216: ('conversation_departures',),
    217: (),  # Adds a member's own mute flag to conversation_participants.
    218: ('account_sanctions',),
    219: (),  # Index for leaving hidden owners out of lists.
    220: ('account_appeals',),  # Plus notifications.appeal_id and a backfill of ban history rows.
    221: (),  # Adds sent_at to account_sanctions.
    # 0222-0223 reviewed at core 0af9aa15 (v0.7.61). SQL and core-query review,
    # not a recovery drill.
    222: ('account_fingerprints',),
    223: ('account_link_reviews',),
    # 0224 reviewed the same way. It also backfills from reports, by trigger afterwards.
    224: ('account_report_records',),
    # 0225 swaps one unique index on reports; no table, column or row changes.
    225: (),
}
CATALOGUE_AUDITED_THROUGH = max(TABLES_ADDED)
# Receiver authority is not disposable inbox/cache state. Compare whole rows:
# quiesce all search writers (capture, delivery, stats/config and staging cleanup)
# across the drill, rather than excluding authority or frozen payloads.
SEARCH_TABLES_ADDED = {
    18: (),  # Oldest search schema in this harness's release candidates.
    19: ('catalog_epochs', 'catalog_scopes'),
    20: ('catalog_snapshots', 'catalog_snapshot_pages'),
    21: (),  # Adds the bounded canonical-byte ledger to catalog_snapshots.
}
SEARCH_AUDITED_THROUGH = max(SEARCH_TABLES_ADDED)
IDENTIFIER = re.compile(r'[a-z_][a-z0-9_]*')


def load_candidate(baseline):
    """The baseline names the release under drill; nothing else may.

    The drill installs from this manifest and asserts every image against it, so
    it gets the same A01 validation `release_acceptance` applies — a manifest of
    a release whose own verification did not pass is not a candidate. Read here
    rather than at each use so a baseline holding no manifest, or a bad one,
    fails at the first line of the action instead of KeyError-ing mid-restore.
    """
    path = Path(baseline) / 'candidate.json'
    candidate = json.loads(path.read_text())
    try:
        validate_candidate(candidate)
    except ValueError as error:
        raise ValueError(f'{path}: {error}') from error
    return candidate


def check_recorded_tag(name, record, candidate):
    """Evidence a restore consumes must come from the release it rebuilds.

    A dump taken on one candidate, restored onto a host installed from another,
    then passes every downstream comparison — because the expected catalogue and
    ledgers come from that same wrong evidence. Every action records
    `candidate_tag`; a record without one is refused, never assumed to match.
    The archived v0.6.4 source results predate the stamping, so the message says
    so: a real refusal must not read as a harness bug.
    """
    recorded = record.get('candidate_tag')
    remedy = '' if recorded else (' (records written before candidate_tag stamping cannot be restored; '
                                  're-run the source actions on this harness)')
    require(recorded == candidate['tag'],
            f"{name} was recorded on {recorded or 'an unrecorded release'}, not {candidate['tag']}{remedy}")


def identifier(name, kind='table'):
    require(isinstance(name, str) and IDENTIFIER.fullmatch(name), f'invalid {kind} name')
    return name


def harness_revision():
    """The sha256 of THIS file — the revision that defines the catalogue."""
    return sha(Path(__file__))


def check_recorded_harness(name, recorded, revision):
    """Evidence a restore consumes must come from the harness revision reading it.

    `release_acceptance prepare` stages six harness files and NOT this one, so
    the source host and the replacement host each run whatever copy the
    operator put there, and `candidate_tag` cannot tell them apart — both hosts
    drill the same release. A data point taken with another revision of this
    file can carry a DIFFERENT CATALOGUE: a key this revision added, a table it
    did not have, a column it excludes. `differing()` would then name those
    keys and `restore` would die as "restored catalogue differs from the backup
    data point" — a harness mismatch reading as DATA LOSS, at the end of a paid
    host-day. Refuse up front, print both revisions, and say which it is.
    """
    require(recorded, f'{name} carries no harness stamp, so it was written before harness revisions '
                      f'were stamped and cannot be compared with this one ({revision[:12]}). This is '
                      'not data loss: re-run the source actions with the files staged on this host.')
    require(recorded == revision,
            f'{name} was written by harness revision {recorded[:12]}, but this host runs '
            f'{revision[:12]}. Two revisions can fingerprint different catalogues, so comparing them '
            'would report a harness mismatch as lost data. This is not data loss: re-run the source '
            'actions with the files staged on this host.')


def fingerprint_sql(table, volatile=(), sealed=(), *, schema=None, digest_rows=False):
    """count(*) plus an order-independent md5 over one table's stable content.

    `to_jsonb(t)` is the WHOLE row, so a column missing from a restored table
    changes the hash. The volatile keys are deleted from that jsonb rather than
    replaced by a hand-written column list, which is what keeps the property for
    every column nobody excluded — including ones a later migration adds. A
    table with nothing volatile produces exactly the SQL the v0.6.x drills
    recorded, so this change moves no existing fingerprint.

    A SEALED column is deleted the same way and put back as its class only
    (see SEALED), so the credential itself never enters the hash, the output
    or a log line.
    """
    identifier(table)
    relation = qualified(schema, table) if schema is not None else table
    item = 'md5(r::text)' if digest_rows else 'r::text'
    keys = row = ''
    dropped = tuple(volatile) + tuple(sealed)
    if dropped:
        keys = " - ARRAY[" + ','.join(f"'{identifier(c, 'column')}'" for c in dropped) + "]::text[]"
    if sealed:
        row = " || jsonb_build_object(" + ','.join(
            f"'{c}', CASE WHEN t.{c} = '' THEN 'none' WHEN t.{c} LIKE 'enc:%' THEN 'sealed' ELSE 'UNSEALED' END"
            for c in sealed) + ")"
        return (f"SELECT count(*)||'|'||md5(COALESCE(string_agg({item},E'\\n' ORDER BY {item}),'')) "
                f"FROM (SELECT (to_jsonb(t){keys}){row} AS r FROM {relation} t) s")
    return (f"SELECT count(*)||'|'||md5(COALESCE(string_agg({item},E'\\n' ORDER BY {item}),'')) "
            f"FROM (SELECT to_jsonb(t){keys} AS r FROM {relation} t) s")


def unsealed_sql(table, column):
    """Count invalid envelope classes, requiring payload for imported actor keys.

    A count and nothing else: the value is never selected."""
    identifier(table)
    identifier(column, 'column')
    if table in REQUIRED_SEALED:
        return f"SELECT count(*) FROM {table} WHERE {column} NOT LIKE 'enc:_%'"
    return f"SELECT count(*) FROM {table} WHERE {column} <> '' AND {column} NOT LIKE 'enc:%'"


def check_sealed(run, tables):
    """Refuse a catalogued credential column holding anything but a sealed value.

    Named by table and column only. psql's answer arrives mixed with compose's
    own lines (see present_tables), so only a line that is exactly a number is
    read; no such line is a refusal, not a pass."""
    for table in tables:
        for column in SEALED.get(table, ()):
            counts = [line.strip() for line in run.sql(unsealed_sql(table, column)).splitlines()
                      if line.strip().isdigit()]
            require(counts, f'{table}.{column}: the sealed-credential check returned no count')
            require(counts[-1] == '0', f'{table}.{column}: {counts[-1]} row(s) hold a credential that is not '
                                       'enc:-sealed; a restore must never yield an unsealed secret')


def expected_ledgers(baseline):
    return json.loads((Path(baseline) / 'expected-ledgers.json').read_text())


def core_schema_version(ledgers):
    """Which core schema the CANDIDATE embeds, per the stage's frozen ledgers.

    `release_acceptance prepare` computes expected-ledgers.json from the frozen
    source migrations, so this is the release's own number rather than a literal
    somebody has to keep current — and, deliberately, not the live database's,
    which is the very thing a restore is being asked to reproduce.
    """
    spec = ledgers.get('schema_migrations')
    version = spec.get('version') if isinstance(spec, dict) else None
    require(isinstance(version, int),
            'expected-ledgers.json names no core schema_migrations version, so the tables this '
            'candidate requires cannot be determined')
    return version


def catalogue_for(core_version):
    """The tables THIS candidate's schema requires, and what to leave out of each.

    Fail-closed at both ends. An older candidate is not asked for tables its
    schema never had (that would fail a correct drill); a candidate newer than
    the audit is REFUSED rather than drilled against a catalogue that has never
    heard of its migrations — certifying "the restored database is the same
    database" while silently ignoring everything a new migration added is the
    failure this catalogue exists to prevent, and it is not detectable after the
    fact from the evidence a drill produces.
    """
    require(core_version <= CATALOGUE_AUDITED_THROUGH,
            f'candidate core schema {core_version} is newer than this catalogue, which is audited '
            f'through {CATALOGUE_AUDITED_THROUGH}: read vidra-core migrations '
            f'{CATALOGUE_AUDITED_THROUGH + 1:04d}..{core_version:04d}, add a TABLES_ADDED line per '
            'version, and catalogue or explicitly exclude every table they CREATE before drilling')
    return {table: volatile for table, (since, volatile) in CATALOGUE.items() if since <= core_version}


def search_schema_version(ledgers):
    spec = ledgers.get('vidra_search_migrations')
    version = spec.get('version') if isinstance(spec, dict) else None
    require(type(version) is int, 'expected-ledgers.json names no vidra_search_migrations version')
    return version


def search_catalogue_for(search_version):
    require(type(search_version) is int and min(SEARCH_TABLES_ADDED) <= search_version <= SEARCH_AUDITED_THROUGH,
            f'candidate search schema {search_version} is outside the audited range '
            f'{min(SEARCH_TABLES_ADDED)}..{SEARCH_AUDITED_THROUGH}: read its migrations before drilling')
    return tuple(table for version, tables in SEARCH_TABLES_ADDED.items()
                 if version <= search_version for table in tables)


def unclassified_tables(added=None):
    """Tables a migration CREATEs that neither the catalogue nor the exclusions know."""
    return sorted(table for tables in (TABLES_ADDED if added is None else added).values()
                  for table in tables if table not in CATALOGUE and table not in EXCLUDED_TABLES)


def missing_tables(expected, present):
    """Tables the candidate's schema requires that the database does not have.

    "Exists and empty" is a PASS — an always-empty table (managed IPFS is off on
    a drill host) still proves the table survived — so emptiness must never read
    as absence and absence must never read as emptiness. psql's own `relation
    does not exist` reaches the operator only as `exit 1; see 0NN-*.log`, so the
    table has to be named here or it is named nowhere.
    """
    return sorted(set(expected) - set(present))


PRESENT_ROW = re.compile(rf'{IDENTIFIER.pattern}\.{IDENTIFIER.pattern}')


def present_tables(output):
    """The qualified names the probe actually found, ignoring everything else.

    `Recorder.run` redirects stderr ONTO stdout and returns the whole log, and
    `deploy/compose.sh` prints `[compose] …` there on every single call, so the
    answer always arrives mixed with lines psql never wrote — and a NOTICE would
    join them. Reading only lines that are exactly `schema.table` means noise
    cannot become a table name, and a genuinely absent table cannot be matched
    by a stray line that happens to contain its name.
    """
    return [line for line in (raw.strip() for raw in output.splitlines()) if PRESENT_ROW.fullmatch(line)]


def qualified(schema, table):
    return f'{identifier(schema, "schema")}.{identifier(table)}'


def split_qualified(name):
    schema, _, table = str(name).partition('.')
    return identifier(schema, 'schema'), identifier(table)


def check_catalogue_present(run, tables, core_version):
    """Prove every required relation EXISTS, by name, before hashing anything.

    Schema-qualified so `search.documents` is covered too: it is the one entry
    the fingerprint reads through a hand-written query, so without this it is
    the one entry whose absence still arrives as an anonymous psql `exit 1`.
    """
    # Re-validated here, not trusted from the caller: this is the one place a
    # relation name is interpolated into SQL as a literal rather than as an
    # identifier, so the guard has to sit at the interpolation.
    pairs = ', '.join("('%s', '%s')" % split_qualified(name) for name in tables)
    found = run.sql("SELECT n.nspname||'.'||c.relname FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    f"WHERE c.relkind IN ('r', 'p') AND (n.nspname, c.relname) IN ({pairs})")
    missing = missing_tables(tables, present_tables(found))
    require(not missing, f'core schema {core_version} requires relations this database does not have: '
                         + ', '.join(missing))


# One key for the shape of the WHOLE public schema, so a table or column lost
# outside the catalogue is still caught. The audit floor is 147, so without
# this a restore that dropped a pre-floor table such as
# `instance_settings`, `audit_log`, `reports`, `user_blocks`, `watched_words`,
# `sessions`, `notifications` or `remote_videos` reported everything intact.
#
# It carries no row data, so it classifies nothing and needs no per-table
# volatility decision, and it only ever compares a database with ITSELF across a
# backup/restore or a reboot — never across releases — so it is
# schema-version-agnostic and needs no expected value.
#
# Stability was checked before adding it: at v0.7.5 / v0.7.3 neither vidra-core
# nor vidra-search issues any DDL outside `migrations/` (no CREATE TABLE, no
# PARTITION OF, no ATTACH PARTITION, no pg_partman), the only extensions are
# uuid-ossp and pg_trgm (functions and operators, no tables), everything
# vidra-search creates lives in the `search` schema, and temp tables live in
# pg_temp. Partition children are excluded regardless, so introducing monthly
# partitions later cannot start a flap between one drill's two fingerprints.
SCHEMA_SHAPE = 'public.schema_shape'
SCHEMA_SHAPE_SQL = (
    "SELECT count(*)||'|'||md5(COALESCE(string_agg("
    "c.relname||'.'||a.attname||':'||format_type(a.atttypid, a.atttypmod), E'\\n' "
    "ORDER BY c.relname, a.attname),'')) "
    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "JOIN pg_attribute a ON a.attrelid = c.oid "
    "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND NOT c.relispartition "
    "AND a.attnum > 0 AND NOT a.attisdropped")

# This view carries access policy without storing any rows. Record its definition
# and grants, and refuse a baseline that lacks its barrier or gives PUBLIC access.
REFERENCE_VIEW = 'public.ipfs_public_reference_videos'
VIEW_DEFINITION_SQL = """
SELECT md5(jsonb_build_array(
    pg_get_viewdef(c.oid), pg_get_userbyid(c.relowner),
    ARRAY(SELECT opt FROM unnest(c.reloptions) opt ORDER BY opt),
    ARRAY(SELECT acl::text FROM unnest(coalesce(c.relacl, acldefault('r', c.relowner))) acl ORDER BY acl::text)
)::text)
FROM pg_class c
WHERE c.oid = to_regclass('{view}') AND c.relkind = 'v'
"""
REFERENCE_VIEW_SQL = VIEW_DEFINITION_SQL.format(view=REFERENCE_VIEW) + """
  AND c.reloptions @> ARRAY['security_barrier=true']
  AND NOT EXISTS (SELECT 1 FROM aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) WHERE grantee = 0)
"""
RETAINED_UPLOAD_VIEWS = ('public.retained_scan_sources', 'public.current_retained_scan_recoveries')

PROCESSED_UPLOAD_CHECKS = ('upload_sessions_purpose_check', 'upload_sessions_processed_filename_check')
UPLOAD_CHECK_SQL = """
SELECT md5(pg_get_constraintdef(oid))
FROM pg_constraint
WHERE conrelid = to_regclass('public.upload_sessions') AND contype = 'c' AND convalidated
  AND conname = '{name}'
"""


def processed_upload_fingerprint(run):
    rows = {}
    for name in PROCESSED_UPLOAD_CHECKS:
        digests = re.findall(r'^[0-9a-f]{32}$', run.sql(UPLOAD_CHECK_SQL.format(name=name)), re.MULTILINE)
        require(len(digests) == 1, f'public.upload_sessions.{name} missing or unvalidated')
        rows[f'public.upload_sessions.{name}'] = digests[0]
    # The drill quiesces writers. Hash the entire protected session and its child
    # rows so restoring a draft without its transfer or pending work is visible.
    # Ordinary resumable uploads keep their existing recovery policy.
    for table, session_key in (('upload_sessions', 'id'), ('upload_chunks', 'upload_id'),
                               ('upload_finalize_jobs', 'upload_id')):
        projection = (f'WITH {table} AS (SELECT t.* FROM public.{table} t '
                      f'WHERE t.{session_key} IN (SELECT id FROM public.upload_sessions '
                      "WHERE purpose = 'processed')) ")
        rows[f'public.{table}.processed'] = run.sql(projection + fingerprint_sql(table, digest_rows=True))
    return rows


# Preserve the archived search-18 projection exactly. From19 onward the FULL
# manifest attests all canonical metadata: a title/id/eligible projection would
# miss lost tags, ownership or sensitive-content policy with the fence intact.
# Those candidates therefore compare whole document rows with writers quiesced.
SEARCH_DOCUMENTS = 'search.documents'
SEARCH_SQL = ("SELECT count(*)||'|'||md5(COALESCE(string_agg(video_id::text||':'||title||':'||eligible::text,"
              "E'\\n' ORDER BY video_id::text),'')) FROM search.documents")


# Rows and columns survive even when a restore silently drops the transactional
# invalidation program. Require every shipped object before accepting a baseline;
# then compare definitions and enabled state across restore, without OIDs.
CATALOG_PROGRAM = 'public.search_catalog_program'
CATALOG_PROGRAM_OBJECTS = {'function:public.search_catalog_mark_dirty()': '-'}
CATALOG_PROGRAM_OBJECTS.update({
    f'trigger:public.{table}.search_catalog_dirty_{operation}': 'O'
    for table in ('videos', 'channels', 'users', 'video_metadata', 'video_tags', 'video_blocks')
    for operation in ('insert', 'update', 'delete', 'truncate')
})
CATALOG_PROGRAM_SQL = (
    "SELECT 'function:public.search_catalog_mark_dirty()|-|'||md5(pg_get_functiondef(p.oid)) "
    "FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
    "WHERE n.nspname = 'public' AND p.proname='search_catalog_mark_dirty' "
    "AND p.pronargs=0 AND p.prorettype='trigger'::regtype "
    "UNION ALL SELECT 'trigger:public.'||c.relname||'.'||t.tgname||'|'||t.tgenabled::text||'|'||"
    "md5(pg_get_triggerdef(t.oid)) FROM pg_trigger t "
    "JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
    "WHERE n.nspname = 'public' AND NOT t.tgisinternal "
    "AND t.tgfoid=to_regprocedure('public.search_catalog_mark_dirty()') "
    "AND c.relname IN ('videos','channels','users','video_metadata','video_tags','video_blocks') "
    "AND t.tgname IN ('search_catalog_dirty_insert','search_catalog_dirty_update',"
    "'search_catalog_dirty_delete','search_catalog_dirty_truncate')")
CATALOG_ERROR_OBJECTS = {
    f'constraint:public.search_catalog_state.search_catalog_error_evidence_{name}': 'T'
    for name in ('pair', 'nonzero')
}
CATALOG_ERROR_SQL = (
    " UNION ALL SELECT 'constraint:public.search_catalog_state.'||conname||'|'||"
    "CASE WHEN convalidated THEN 'T' ELSE 'F' END||'|'||md5(pg_get_constraintdef(oid)) "
    "FROM pg_constraint WHERE conrelid='public.search_catalog_state'::regclass "
    "AND contype='c' AND conname IN ('search_catalog_error_evidence_pair',"
    "'search_catalog_error_evidence_nonzero')")


def catalog_program_fingerprint(run, core_version=187):
    expected = dict(CATALOG_PROGRAM_OBJECTS)
    query = CATALOG_PROGRAM_SQL
    if core_version >= 188:
        expected.update(CATALOG_ERROR_OBJECTS)
        query += CATALOG_ERROR_SQL
    objects = {}
    for line in run.sql(query).splitlines():
        # Recorder includes Compose diagnostics; only exact evidence rows count.
        match = re.fullmatch(r'((?:function|trigger|constraint):[^|]+)\|([-ADORTF])\|([0-9a-f]{32})', line)
        if not match:
            continue
        key, mode, digest = match.groups()
        require(key not in objects, f'duplicate catalog program object: {key}')
        require(key in expected, f'unexpected catalog program object: {key}')
        require(mode == expected[key], f'catalog program is not enabled/validated as shipped: {key}')
        objects[key] = f'{mode}|{digest}'
    missing = sorted(set(expected) - set(objects))
    require(not missing, 'missing catalog program objects: ' + ', '.join(missing))
    canonical = '\n'.join(f'{key}|{objects[key]}' for key in sorted(objects))
    return f'{len(objects)}|{hashlib.sha256(canonical.encode()).hexdigest()}'


def fingerprint(run, core_version, search_version):
    tables = catalogue_for(core_version)
    search_tables = search_catalogue_for(search_version)
    # Existence first, in ONE query, before anything is hashed: a relation the
    # schema requires but the database lacks must fail by NAME, not as an
    # anonymous psql exit 1 buried in a private log.
    check_catalogue_present(run, [qualified('public', table) for table in tables] + [SEARCH_DOCUMENTS]
                            + [qualified('search', table) for table in search_tables],
                            core_version)
    check_sealed(run, tables)
    program = catalog_program_fingerprint(run, core_version) if core_version >= 187 else None
    rows = {table: run.sql(fingerprint_sql(table, volatile, SEALED.get(table, ()),
                                        digest_rows=table in DIGEST_ROW_TABLES))
            for table, volatile in tables.items()}
    rows[SEARCH_DOCUMENTS] = run.sql(SEARCH_SQL if search_version == 18
                                    else fingerprint_sql('documents', schema='search'))
    rows[SCHEMA_SHAPE] = run.sql(SCHEMA_SHAPE_SQL)
    if core_version >= 194:
        digests = re.findall(r'^[0-9a-f]{32}$', run.sql(REFERENCE_VIEW_SQL), re.MULTILINE)
        require(len(digests) == 1, f'{REFERENCE_VIEW} missing, lacks its security barrier, or grants PUBLIC access')
        rows[REFERENCE_VIEW] = digests[0]
    if core_version >= 195:
        # These definitions decide whether the worker can process an original again.
        # The enrollment rows alone cannot detect a different eligibility predicate.
        for view in RETAINED_UPLOAD_VIEWS:
            output = run.sql(VIEW_DEFINITION_SQL.format(view=view))
            digests = re.findall(r'^[0-9a-f]{32}$', output, re.MULTILINE)
            require(len(digests) == 1, f'{view} missing or invalid')
            rows[view] = digests[0]
    if core_version >= 196:
        rows.update(processed_upload_fingerprint(run))
    for table in search_tables:
        rows[qualified('search', table)] = run.sql(fingerprint_sql(
            table, schema='search', digest_rows=table == 'catalog_snapshot_pages'))
    if search_tables:
        rows['search.schema_shape'] = run.sql(SCHEMA_SHAPE_SQL.replace("n.nspname = 'public'", "n.nspname = 'search'"))
    if program is not None:
        rows[CATALOG_PROGRAM] = program
    return rows


def differing(before, after):
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))


def parse_backup_done(log):
    matches = re.findall(r'done — database (vidra-\d{8}T\d{6}Z\.dump\.gz), config (vidra-config-\d{8}T\d{6}Z\.tar\.gz)', log)
    require(len(matches) == 1, 'backup did not report exactly one finished dump/config pair')
    dump, config = matches[0]
    require(dump.removeprefix('vidra-').removesuffix('.dump.gz') == config.removeprefix('vidra-config-').removesuffix('.tar.gz'),
            'dump and config archive stamps differ')
    return dump, config


def check_config_archive(path, live_root):
    with tarfile.open(path) as archive:
        members = {m.name.removeprefix('./'): m for m in archive.getmembers() if m.isfile()}
        require(set(members) == CONFIG_MEMBERS, f'config archive members {sorted(members)}')
        hashes = {}
        for name, member in members.items():
            data = archive.extractfile(member).read()
            hashes[name] = hashlib.sha256(data).hexdigest()
            if live_root is not None:
                require(hashes[name] == sha(live_root / name), f'{name}: archive differs from the live file')
    return hashes


def http(path, timeout=5):
    started = time.time()
    try:
        with urllib.request.urlopen('http://127.0.0.1:8080' + path, timeout=timeout) as response:
            return {'path': path, 'status': response.status, 'body': response.read(2048).decode(errors='replace'),
                    'at': started}
    except urllib.error.HTTPError as error:
        return {'path': path, 'status': error.code, 'body': error.read(2048).decode(errors='replace'), 'at': started}
    except (OSError, urllib.error.URLError) as error:
        return {'path': path, 'status': None, 'error': type(error).__name__, 'at': started}


def api_identity(run):
    cid = run.compose('ps', '-q', 'api').strip()
    require(cid, 'api container missing')
    info = json.loads(run.run(['docker', 'inspect', cid], 'inspect-api'))[0]
    return {'id': info['Id'], 'started_at': info['State']['StartedAt'], 'restart_count': info['RestartCount']}


def snapshot(run, candidate, baseline, with_images=True):
    # One read of the frozen ledgers serves both halves of the snapshot: which
    # tables this candidate's schema requires, and which versions it must be at.
    ledgers = expected_ledgers(baseline)
    result = {'at': time.time(), 'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
              'catalogue': fingerprint(run, core_schema_version(ledgers), search_schema_version(ledgers)), 'ledgers': {},
              'api': api_identity(run)}
    if with_images:
        result['runtime'] = runtime.runtime_snapshot(run, candidate)
    for table, spec in ledgers.items():
        actual = run.sql(f'SELECT version, dirty FROM {table}')
        check_ledger(actual, spec['version'])
        result['ledgers'][table] = actual
    return result


def wait(check, timeout, pause=2):
    deadline = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        require(time.monotonic() < deadline, 'timed out waiting for recovery')
        time.sleep(pause)


def fault(run, candidate, baseline, service, result):
    require(service in FAULT_SERVICES, 'unsupported fault service')
    probes = ('/readyz', '/api/v1/videos?limit=1', '/api/v1/videos/search?q=recovery')
    result['before'] = snapshot(run, candidate, baseline)
    result['before_probes'] = [http(p) for p in probes]
    require(result['before_probes'][0]['status'] == 200, 'stack not ready before the fault')
    result['stopped_at'] = time.time()
    run.compose('stop', service)
    time.sleep(10)
    result['during_probes'] = [http(p) for p in probes]
    result['started_at'] = time.time()
    run.compose('start', service)
    runtime.wait_for_runtime(run)
    ready = wait(lambda: (p := http('/readyz'))['status'] == 200 and p, 300)
    result['ready_probe'] = ready
    result['recovery_seconds'] = round(ready['at'] - result['started_at'], 3)
    result['after_probes'] = [http(p) for p in probes]
    result['after'] = snapshot(run, candidate, baseline)
    # Recovery must come from the process reconnecting, not from someone (or
    # Docker's restart policy) replacing the api container behind the probe.
    require(result['after']['api'] == result['before']['api'], 'api container restarted during the fault')
    changed = differing(result['before']['catalogue'], result['after']['catalogue'])
    require(not changed, f'{service} outage changed persisted state: {changed}')
    result['checks'][f'{service}_outage_recovered_without_api_restart'] = 'PASS'


def backup(run, candidate, baseline, stage, result):
    result['before'] = snapshot(run, candidate, baseline)
    log = run.run(['bash', 'deploy/backup.sh'], 'backup', timeout=1800)
    result['after'] = snapshot(run, candidate, baseline)
    changed = differing(result['before']['catalogue'], result['after']['catalogue'])
    require(not changed, f'writes landed during the backup, so the recovered data point is ambiguous: {changed}')
    dump, config = parse_backup_done(log)
    backups = INSTALL / 'backups'
    marker = (backups / 'last_success').read_text().split()
    require(len(marker) == 2 and marker[1] == dump, 'last_success does not name this dump')
    for name in (dump, config):
        require((backups / name).stat().st_mode & 0o077 == 0, f'{name} is readable beyond its owner')
    listing = run.run(['sh', '-c', f'gzip -dc {backups / dump} | docker exec -i "$(bash deploy/compose.sh ps -q postgres)" pg_restore -l'],
                      'backup-list')
    entries = {line for line in listing.splitlines() if not line.startswith(';')}
    for needle in ('SCHEMA - search', 'TABLE DATA public users', 'TABLE DATA public user_mfa',
                   'TABLE DATA public schema_migrations', 'TABLE DATA public vidra_search_migrations',
                   'TABLE DATA search documents'):
        require(any(needle in entry for entry in entries), f'dump lacks {needle}')
    result['config_members_sha256'] = check_config_archive(backups / config, INSTALL)
    handoff = stage / 'private' / 'handoff'
    handoff.mkdir(mode=0o700)
    for name in (dump, config):
        shutil.copy2(backups / name, handoff / name)
    result['handoff'] = {name: sha(handoff / name) for name in (dump, config)}
    result['data_point'] = {'catalogue': result['after']['catalogue'], 'ledgers': result['after']['ledgers'],
                            'marker': ' '.join(marker)}
    result['media'] = ('STORAGE_BACKEND=s3: media stays in the dedicated test bucket by design and is not in '
                       'either archive; restore.sh verify-blobs is the media reconciliation.')
    result['checks']['backup_contains_both_schemas_ledgers_mfa_and_config'] = 'PASS'


def check_failed_backup(before, after, output):
    """The shipped contract, not a stricter invented one: backup.sh writes to
    `.part` and renames only after pg_restore -l passes, so a failed run may leave
    its private `.part` (tests/backup_test.py asserts exactly that) but must not
    publish a dump or config archive, touch an existing file, or advance
    last_success — the marker `vidra doctor` trusts."""
    changed = sorted(name for name in before if after.get(name) != before[name])
    require(not changed, f'a failed backup changed or removed existing files: {changed}')
    new = sorted(set(after) - set(before))
    require(all(name.endswith('.part') for name in new), f'a failed backup published files: {new}')
    require('done — database' not in output, 'failed backup reported success')
    return new


def failed_backup(run, result):
    backups = INSTALL / 'backups'
    before = {p.name: sha(p) for p in backups.iterdir() if p.is_file()}
    env = dict(run.env, POSTGRES_DB='vidra_recovery_fault_missing')
    output = run.run(['bash', 'deploy/backup.sh'], 'failed-backup', env=env, expected=1)
    after = {p.name: sha(p) for p in backups.iterdir() if p.is_file()}
    result['partial_files_left'] = check_failed_backup(before, after, output)
    for name in result['partial_files_left']:
        require((backups / name).stat().st_mode & 0o077 == 0, f'{name} is readable beyond its owner')
    result['failure_tail'] = output.strip().splitlines()[-3:]
    result['checks']['failed_backup_exits_nonzero_and_advertises_nothing'] = 'PASS'


def source_loss(run, candidate, baseline, result):
    result['before'] = snapshot(run, candidate, baseline)
    result['stopped_at'] = time.time()
    run.compose('stop')
    left = run.compose('ps', '-q').split()
    require(not left, 'containers still running after the simulated host loss')
    # `compose stop` removes no volume, but nothing here enumerates them, so the
    # check claims only what it asserts. Renamed after the v0.6.4 run; that
    # evidence keeps the earlier key `source_stack_stopped_volumes_retained`.
    result['checks']['source_stack_stopped_no_container_left'] = 'PASS'


def restore(run, candidate, baseline, stage, handoff, source_loss_result, result):
    installer = baseline / 'install.sh'
    revision = harness_revision()
    check_recorded_tag('source-loss evidence', source_loss_result, candidate)
    # Both records cross hosts, and this action is the only place either is
    # consumed: the source-loss record supplies the recorded recovery timeline
    # and the backup record supplies the catalogue this restore is compared
    # against. Guarding only one would let a half-re-staged drill publish a
    # measurement from one revision beside a comparison from another.
    check_recorded_harness('source-loss evidence', source_loss_result.get('tool_sha256'), revision)
    # The same blank-host guard the runtime milestone used: native Ubuntu 24.04
    # AMD64, root in a systemd VM, and no deployment tree, CLI or container
    # runtime. A populated original destination can never pass as a replacement.
    result['before'] = runtime.host_facts()
    runtime.check_host(result['before'])
    run.run(['ss', '-lntup'], 'before-listeners', cwd=stage)
    files = {p.name: p for p in handoff.iterdir()}
    dumps = [n for n in files if n.endswith('.dump.gz')]
    configs = [n for n in files if n.startswith('vidra-config-')]
    require(len(dumps) == 1 and len(configs) == 1, 'handoff must hold one dump and one config archive')
    expected = json.loads((handoff.parent / 'backup-result.json').read_text())
    require(expected['status'] == 'PASS', 'source backup did not pass')
    # The dump about to be restored was produced by that backup, onto a host
    # this action is about to install from `candidate`; a dump from another
    # release would be restored under the wrong images and still match the
    # catalogue it was taken with.
    check_recorded_tag('source backup', expected, candidate)
    # Before the installer, and long before the catalogue comparison at the end
    # of this action: a revision mismatch here is what would otherwise surface
    # as "restored catalogue differs from the backup data point".
    check_recorded_harness('source backup', expected.get('tool_sha256'), revision)
    for name, digest in expected['handoff'].items():
        require(sha(files[name]) == digest, f'{name}: transferred bytes differ from the source backup')
    result['timeline'] = {'source_stopped_at': source_loss_result['stopped_at'], 'install_started_at': time.time()}
    run.run(['sh', str(installer), '--yes', '--ref', candidate['tag'], '--dir', str(INSTALL)], 'install', cwd=stage)
    require(not (INSTALL / '.git').exists(), 'installer used a checkout, not the released bundle')
    manifest = (INSTALL / 'vidra-bundle.manifest').read_text().splitlines()
    require(f"tag={candidate['tag']}" in manifest and f"core_commit={candidate['repositories']['vidra-core']['revision']}" in manifest,
            'installed bundle is not the frozen candidate')
    require(sha('/usr/local/bin/vidra') == candidate['assets'][f"vidra_{candidate['tag']}_linux_amd64"]['sha256'], 'CLI drift')
    require(not (INSTALL / 'env/production.env').exists(), 'installer wrote configuration before the restore')
    result['timeline']['config_restore_at'] = time.time()
    # deploy/README.md "Disaster recovery", step 3, verbatim: configuration FIRST.
    run.run(['tar', '-xzf', str(handoff / configs[0]), '-C', str(INSTALL)], 'restore-config')
    require(check_config_archive(handoff / configs[0], INSTALL) == expected['config_members_sha256'], 'restored config differs')
    # The same, and only, adaptation every acceptance deployment since v0.6.4
    # has used: the six application image references pinned to the frozen
    # digests — of the baseline's candidate, not of some other release.
    # Deployment scripts must still match the released bundle byte for byte.
    for name, digest in json.loads((baseline / 'frozen-deploy-hashes.json').read_text()).items():
        require(sha(INSTALL / name) == digest, f'installed deployment source differs: {name}')
    shutil.copyfile(baseline / 'pinned-prod.yml', INSTALL / 'docker-compose.prod.yml')
    result['deployment_adaptation'] = 'six application image references replaced with frozen digests; scripts unchanged'
    run.compose('up', '-d', 'postgres')
    wait(lambda: 'healthy' in run.run(['docker', 'inspect', '--format', '{{.State.Health.Status}}',
                                        run.compose('ps', '-q', 'postgres').strip()], 'postgres-health'), 300)
    result['timeline']['restore_started_at'] = time.time()
    restore_log = run.run(['bash', 'deploy/restore.sh', '--yes', str(handoff / dumps[0])], 'restore', timeout=3600)
    result['timeline']['restore_finished_at'] = time.time()
    result['verify_blobs_lines'] = [l for l in restore_log.splitlines() if 'verify-blobs' in l or 'missing' in l.lower()][-10:]
    run.run(['bash', 'deploy/deploy.sh'], 'deploy', timeout=3600)
    runtime.wait_for_runtime(run)
    result['timeline']['ready_at'] = wait(lambda: (p := http('/readyz'))['status'] == 200 and p['at'], 600)
    result['after'] = snapshot(run, candidate, baseline)
    changed = differing(expected['data_point']['catalogue'], result['after']['catalogue'])
    require(not changed, f'restored catalogue differs from the backup data point: {changed}')
    require(result['after']['ledgers'] == expected['data_point']['ledgers'], 'restored ledgers differ')
    t = result['timeline']
    result['measured'] = {
        'source_loss_to_ready_seconds': round(t['ready_at'] - t['source_stopped_at'], 3),
        'install_to_ready_seconds': round(t['ready_at'] - t['install_started_at'], 3),
        'restore_script_seconds': round(t['restore_finished_at'] - t['restore_started_at'], 3),
        'objective': 'none approved for this candidate; measurement only'}
    result['checks']['replacement_host_restore_matches_backup_data_point'] = 'PASS'


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['snapshot', 'fault', 'backup', 'failed-backup', 'source-loss', 'restore'])
    parser.add_argument('--stage', type=Path, required=True, help='new attempt directory per action')
    parser.add_argument('--baseline', type=Path, default=DEFAULT_BASELINE,
                        help='prepared runtime stage of the candidate under drill (default: the v0.6.4 stage)')
    parser.add_argument('--service', choices=FAULT_SERVICES)
    parser.add_argument('--handoff', type=Path, help='restore: directory holding the transferred dump/config')
    parser.add_argument('--source-loss', type=Path, help='restore: source-loss result.json')
    parser.add_argument('--acknowledge', help='restore: must be "replacement-host"')
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    baseline = args.baseline.resolve()
    os.umask(0o077)
    stage = args.stage.resolve()
    require(not stage.exists(), 'use a new stage per attempt; failed evidence is retained')
    stage.mkdir(parents=True, mode=0o700)
    run = runtime.Recorder(stage)
    result = {'status': 'UNVERIFIED', 'action': args.action, 'service': args.service,
              'baseline': str(baseline), 'started_at': time.time(), 'checks': {}}
    try:
        candidate = load_candidate(baseline)
        # Every action stamps the release it ran on, so the records `restore`
        # consumes can be checked against the release it is rebuilding.
        result['candidate_tag'] = candidate['tag']
        if args.action == 'snapshot':
            result['snapshot'] = snapshot(run, candidate, baseline)
        elif args.action == 'fault':
            fault(run, candidate, baseline, args.service, result)
        elif args.action == 'backup':
            backup(run, candidate, baseline, stage, result)
        elif args.action == 'failed-backup':
            failed_backup(run, result)
        elif args.action == 'source-loss':
            source_loss(run, candidate, baseline, result)
        else:
            require(args.acknowledge == 'replacement-host', 'explicit replacement-host acknowledgement required')
            restore(run, candidate, baseline, stage, args.handoff.resolve(),
                    json.loads(args.source_loss.read_text()), result)
        result['status'] = 'PASS'
    except Exception as error:  # every failure is recorded, never swallowed
        result['status'] = 'FAIL'
        result['error'] = f'{type(error).__name__}: {error}'
        raise
    finally:
        result['finished_at'] = time.time()
        # Stamped on EVERY result, the way peertube_release_checks already
        # does: a record can only be checked against the harness that reads it
        # if it says which harness wrote it. Set in `finally` so a failed
        # action is stamped too — its evidence is retained and read later.
        result['tool_sha256'] = harness_revision()
        runtime.save(stage / 'result.json', result)
    print(json.dumps({'status': result['status'], 'checks': result['checks']}))


if __name__ == '__main__':
    main()
