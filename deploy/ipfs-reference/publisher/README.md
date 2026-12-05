# Publishing an approved S3-backed IPFS video

The publisher reads one approved HLS generation from a private S3 reference origin
and gives Kubo a stable URL for each object. Kubo keeps the directory structure,
block hashes and offsets on disk. It reads media bytes from the exact S3 versions
when a peer requests them. Both the initial add and subsequent playback read from S3.
A reference pin depends on the origin, its read credential and those object versions.

The add uses the frozen 1 MiB chunker (`chunker=size-1048576`, spec 0.5).
Roots published before that change were added at Kubo's 256 KiB default and
can never match a 1 MiB build: re-publish each one on an empty node and compare
the new root before relying on it. Each journal receipt records its chunk size;
a receipt without one is treated as 256 KiB, and `publish` on that approval
fails instead of returning the old root. Withdrawal still works on it.

## Publish one video

1. Obtain approval to distribute the specific video on the intended network.
   On the global network other peers can keep a copy after withdrawal.
2. Review the manifest for that video. It binds the video ID and master key to
   each object's key, S3 version ID, byte length and SHA-256. Install it as
   `<video-uuid>.json` in the origin's operator-controlled approval directory.
   The service must be able to read the file. Only the operator should be able
   to replace or remove it.
3. Start the dedicated reference origin and Kubo. Use URLStore, raw leaves and
   a fresh repository for the first adoption. Bind the authenticated RPC and
   reference origin to loopback. Start offline for initial verification. Keep
   regular catalogue copying disabled on this node. Give the publisher a private,
   persistent state directory. Its default is
   `/var/lib/vidra-ipfs-reference/publications`. The process creates it with mode
   0700 if its parent exists and is writable.
4. Build and run the publisher with Go 1.22 or later. Set `APPROVAL_FILE` to the
   installed manifest and `KUBO_TOKEN_FILE` to the private bearer-token file.

   ```sh
   cd deploy/ipfs-reference/publisher
   go build -trimpath -o vidra-reference-publish .
   ./vidra-reference-publish -manifest "$APPROVAL_FILE" -rpc-token-file "$KUBO_TOKEN_FILE"
   ```

   The default RPC and origin ports are 5181 and 8785. The token needs Kubo
   `/api/v0/add`, `/api/v0/pin/add`, `/api/v0/pin/ls` and `/api/v0/pin/rm`.
   The publisher checks the HLS links and SHA-256 digests and records the
   expected root before committing it. It rechecks approval and prints the
   recursively pinned directory CID. The playback entry point is
   `/ipfs/<directory-cid>/master.m3u8`.
5. Restart the offline node. Read every HLS file by CID and compare its
   SHA-256 with the manifest. Seek into the video and decode frames. Inspect
   Kubo's URLStore entries and compare the repository size before and after.
   Temporarily deny access to the reference origin and verify a cold media
   read fails to return the expected bytes. Restore access and repeat the read.
   A gateway can return HTTP 200 before it encounters a source-read error.
6. For a video explicitly approved for the global network, enable public
   peering on the dedicated node and advertise the verified pin. Retrieve
   the CID from an independent peer and repeat the integrity and playback
   checks. Keep the Kubo RPC and reference origin private.

The synthetic test namespace accepts an operator-created HLS test pattern.
Catalogue videos use the live eligibility view and a native, versioned HLS
generation. The origin checks catalogue eligibility during block reads.
Installing a manifest or enabling the old catalogue backfill are separate
operations. The publisher accepts one manifest per invocation.

## Withdraw and recover

Remove the approval from the origin first. Reconcile using the original
manifest path, including when the file is gone. This uses the journal to
withdraw the managed recursive pin and retain roots another approval uses.

```sh
./vidra-reference-publish -reconcile -manifest "$APPROVAL_FILE" -rpc-token-file "$KUBO_TOKEN_FILE"
```

Use the same command after an interrupted pin request. A printed CID confirms
an approved, recursively pinned root. If the command reports a missing pin and
the approval still applies, rerun the publication command. A previously pinned
root owned by another operator remains their responsibility. Confirm withdrawal
with a cold media read and verify any other approved video sharing the same
source blocks.

Back up the approval manifests, the publication journal, the node identity and
the origin configuration with the operator's encrypted recovery materials.
Preserve the corresponding immutable S3 versions. To rebuild, restore the
approvals and source access, repeat publication on an empty offline node and
compare each resulting CID to the saved CID before advertising it again.

### Rebuild with replacement object versions

A recovery bucket may assign different VersionIds, as Backblaze B2 does for
replicas. Retain the original approval and journal as evidence of the approved
object set and expected directory CID. Start with a new offline Kubo repository
so cached URLStore records cannot send cold reads to the lost origin.

For each still-approved video, read the corresponding version of every object
from recovery. Compare each full-file SHA-256, byte length and relative HLS path
with the saved manifest. Build a candidate for the replacement origin using
the same video UUID and master key. Update each object's `version_id` and
recompute `id` using `object_id` in the reference origin. The native preparer
can regenerate these fields from an eligible generation whose current objects
match the verified versions. Review the entire candidate before installing it.
[Native manifest preparation](../PREPARATION.md)

Publish only the reapproved manifest to the offline node with the recorded Kubo
version, publisher and import settings. Compare the new CID with the saved CID,
inspect the recursive pin inventory, restart cold, verify all file hashes, and
seek and decode playback through the replacement origin. A mismatch keeps
the node offline. Obtain fresh authorization for peering after a successful
rebuild.
[Recovery after primary bucket loss](https://vidra.yosef.app/docs/install/production#rebuilding-a-pin-after-losing-the-primary-bucket)
