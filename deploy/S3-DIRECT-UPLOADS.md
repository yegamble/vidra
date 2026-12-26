# Direct S3 uploads from Studio

Keep `STORAGE_S3_DIRECT_UPLOADS=false` until a coordinated release includes
core migration **0208**, the API and worker changes, the Compose setting and a
compatible Studio. The template alone does not enable support.

Studio can send 8 MiB parts directly to S3, with a shorter final part when
needed. The API authorizes each part and signs its length and SHA-256. The
worker verifies the completed object before normal processing. Keep quotas,
size limits, scanning and [large upload processing](./UPLOAD-NORMALIZER.md)
in place. Direct transfer does not shorten encoding time.

## Prepare the bucket

1. Use `STORAGE_BACKEND=s3` and `STORAGE_S3_USE_SSL=true`. Check that Studio
   browsers can reach the signed bucket host over HTTPS on an origin separate
   from Studio so browser cookies stay with Studio. Keep `uploads/`
   private and outside public CDN routes. Never record signed URLs in logs.
2. Check that the storage credential can initiate, list parts, complete and
   abort multipart uploads, and read, inspect and delete staged objects.
   The provider must validate SHA-256 per part, return the checksum in
   the UploadPart response and ListParts, and support composite SHA-256 on
   completion and HeadObject.
3. Add a lifecycle rule scoped to `uploads/` to abort incomplete multipart
   uploads after the 24-hour resume window plus time for the worker queue,
   for example after three days. Avoid expiring completed objects with this rule.
4. Add this rule to the bucket's CORS configuration. Replace
   the example with the exact Studio origin, including any nonstandard port.
   Check that no broader rule already allows cross-origin writes.

   ```json
   {
     "AllowedOrigins": ["https://studio.example.com"],
     "AllowedMethods": ["PUT"],
     "AllowedHeaders": ["Content-Type", "x-amz-checksum-sha256"],
     "ExposeHeaders": ["x-amz-checksum-sha256"]
   }
   ```

## Enable and verify

Use the normal deployment gates with the flag off. Verify migration 0208
and upgrade all API and worker replicas before enabling the new frontend.
In staging, set `STORAGE_S3_DIRECT_UPLOADS=true` in the deployment env file
and redeploy. Only new sessions that request direct upload can use it.
Existing sessions keep their original transport.

Upload a private test video larger than 16 MiB. Confirm the session response
contains `direct_upload: true`, the browser's CORS preflight succeeds and
part PUTs go to the bucket. Interrupt and resume, then verify processing and
playback. A successful upload through the API alone does not verify this path.
Repeat the rollout in production only after these checks pass.

## Disable or roll back

Temporarily block new `POST /api/v1/videos/{id}/upload-session` and
`POST /api/v1/videos/{id}/replace-session` requests at the edge. Keep signing,
completion, workers and bucket CORS available. Disabling the flag immediately
prevents active sessions from obtaining new signatures. Wait for this query
to return zero before changing the flag or reverting either component.

```sql
SELECT count(*) FROM upload_sessions s
WHERE s.s3_upload_id <> ''
  AND (s.state IN ('active', 'queued', 'processing')
       OR EXISTS (SELECT 1 FROM upload_finalize_jobs j
                  WHERE j.upload_id = s.id AND j.state IN ('pending', 'running')));
```

Set `STORAGE_S3_DIRECT_UPLOADS=false`, redeploy and reopen session creation.
Verify a fresh upload uses the API. For a release rollback, follow the
[normal rollback procedure](./README.md#everyday-operations) with the flag off. Retain the
incomplete-upload cleanup rule.
