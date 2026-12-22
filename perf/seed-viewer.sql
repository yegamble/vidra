-- perf/seed-viewer.sql — give the signed-in benchmark viewer a realistic graph.
-- Register the account through the API first (bench.sh does), then run this:
-- 200 follows, 30 muted accounts, 20 blocked users, ~500 history rows.
\set viewer '(SELECT id FROM users WHERE username = ''benchviewer'')'
INSERT INTO channel_follows (follower_id,channel_id)
 SELECT :viewer, id FROM (SELECT id, row_number() OVER (ORDER BY handle) rn FROM channels WHERE handle LIKE 'chan%') c WHERE rn%25=0 ON CONFLICT DO NOTHING;
INSERT INTO watch_history (user_id,video_id,position_seconds)
 SELECT :viewer, id, 30 FROM (SELECT id, row_number() OVER (ORDER BY created_at DESC) rn FROM videos WHERE privacy='public' AND state='published') v WHERE rn%360=0 ON CONFLICT DO NOTHING;
INSERT INTO muted_accounts (muter_id,muted_id) SELECT :viewer, id FROM users WHERE username ~ '^user[123][0-9]$' ON CONFLICT DO NOTHING;
INSERT INTO user_blocks (blocker_id,blocked_id) SELECT :viewer, id FROM users WHERE username ~ '^user[45][0-9]$' ON CONFLICT DO NOTHING;
