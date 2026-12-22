-- perf/seed.sql — production-scale synthetic corpus for the read-path baseline.
-- Run against a FRESH, migrated, disposable database only:
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -q -f perf/seed.sql
-- Shape: 20k users, 5k channels, 200k videos (182k public+published, cubic skew
-- toward low-numbered channels), 400k video_files, ~280k tags, 2.07M comments
-- (three hot threads of 50k/10k/5k), 1M ratings, ~420k follows, ~1.2M history.
-- Deterministic: no random(), so two seeds produce the same plans.
SET synchronous_commit = off;
CREATE TEMP TABLE w(i serial, word text);
INSERT INTO w(word) SELECT unnest(string_to_array('morning coffee routine gopher deep dive sunset timelapse kitchen tips ambient synth mix guitar lesson travel vlog mountain hike review unboxing tutorial linux kernel postgres query cooking pasta garden tomato woodworking bench river fishing camera lens piano jazz history rome space rocket launch chess opening endgame bicycle repair marathon training sourdough bread budget home server network router keyboard mechanical painting watercolor drone footage coast winter storm documentary interview podcast episode live concert acoustic cover speedrun retro console restoration engine motorcycle sailing knots astronomy telescope nebula language spanish grammar math calculus proof physics quantum biology cell economics market startup design typography font film analysis poetry reading yoga stretch climbing boulder surf wave skate trick',' '));
INSERT INTO users (username,email,password_hash,display_name,email_verified)
 SELECT 'user'||g, 'user'||g||'@example.test', 'x', 'User '||g, true FROM generate_series(1,20000) g;
CREATE TEMP TABLE u AS SELECT id, row_number() OVER (ORDER BY username) rn FROM users WHERE username LIKE 'user%';
INSERT INTO channels (owner_id,handle,display_name,description)
 SELECT id, 'chan'||rn, 'Channel '||rn, 'about channel '||rn FROM u WHERE rn<=5000;
CREATE TEMP TABLE c AS SELECT id, row_number() OVER (ORDER BY handle) rn FROM channels WHERE handle LIKE 'chan%';
CREATE INDEX ON c(rn); CREATE INDEX ON u(rn); ANALYZE c; ANALYZE u;
INSERT INTO videos (channel_id,title,description,privacy,state,created_at,updated_at,category,language,is_sensitive)
 SELECT c.id,
   (SELECT string_agg(word,' ') FROM w WHERE i IN (1+(g*7)%120, 1+(g*13)%120, 1+(g*31)%120, 1+(g*101)%120))||' '||g,
   repeat('Description text for video '||g||'. ', 8),
   CASE WHEN g%20=0 THEN 'unlisted' WHEN g%33=0 THEN 'private' ELSE 'public' END,
   CASE WHEN g%50=0 THEN 'draft' ELSE 'published' END,
   now() - (g||' minutes')::interval*7, now() - (g||' minutes')::interval*7,
   (ARRAY['music','gaming','education','science','travel','food'])[1+g%6], (ARRAY['en','fr','es','de'])[1+g%4], g%40=0
 FROM generate_series(1::bigint,200000::bigint) g
 JOIN c ON c.rn = 1 + (floor(5000*power(((g*2654435761)%1000003)/1000003.0, 3)))::int;
CREATE TEMP TABLE v AS SELECT id, row_number() OVER (ORDER BY created_at DESC) rn FROM videos WHERE privacy='public' AND state='published';
CREATE TEMP TABLE va AS SELECT id, row_number() OVER (ORDER BY created_at DESC) rn FROM videos;
CREATE INDEX ON v(rn); CREATE INDEX ON va(rn); ANALYZE v; ANALYZE va;
INSERT INTO video_files (video_id,kind,storage_key,content_type,original_name,size_bytes)
 SELECT id,'thumbnail','videos/'||id||'/thumb.jpg','image/jpeg','thumb.jpg',40000 FROM va;
INSERT INTO video_files (video_id,kind,storage_key,content_type,original_name,size_bytes)
 SELECT id,'original','videos/'||id||'/source.mp4','video/mp4','source.mp4',50000000 FROM va;
INSERT INTO video_view_counts (video_id,views) SELECT id, (1000000/(1+rn%5000))::bigint + rn%97 FROM va ON CONFLICT DO NOTHING;
INSERT INTO video_tags (video_id,tag)
 SELECT va.id, w.word FROM va JOIN w ON w.i IN (1+(va.rn*3)%120, 1+(va.rn*17)%120, 1+(va.rn*29)%120) ON CONFLICT DO NOTHING;
INSERT INTO comments (video_id,user_id,body,created_at)
 SELECT va.id, u.id, 'comment body number '||g||' lorem ipsum dolor sit amet', now() - ((g%100000)||' minutes')::interval
 FROM generate_series(1::bigint,2000000::bigint) g
 JOIN va ON va.rn = CASE WHEN g%2=0 THEN 1+(g/2)%2000 ELSE 1+(g*7919)%200000 END
 JOIN u ON u.rn = 1+(g*104729)%20000;
INSERT INTO comments (video_id,user_id,body,created_at)
 SELECT v.id, u.id, 'hot thread comment '||g, now() - ((g%50000)||' seconds')::interval
 FROM generate_series(1::bigint,65000::bigint) g
 JOIN v ON v.rn = CASE WHEN g<=50000 THEN 10 WHEN g<=60000 THEN 11 ELSE 12 END
 JOIN u ON u.rn = 1+(g*7)%20000;
INSERT INTO video_ratings (video_id,user_id,rating)
 SELECT va.id, u.id, CASE WHEN g%9=0 THEN 'dislike' ELSE 'like' END FROM generate_series(1::bigint,1000000::bigint) g
 JOIN va ON va.rn = 1+(g*7919)%50000 JOIN u ON u.rn = 1+(g*104729+g/50000)%20000 ON CONFLICT DO NOTHING;
INSERT INTO channel_follows (follower_id,channel_id)
 SELECT u.id, c.id FROM generate_series(1::bigint,400000::bigint) g
 JOIN u ON u.rn = 1+g%20000 JOIN c ON c.rn = 1+(g*7919+g/20000*131)%5000 ON CONFLICT DO NOTHING;
INSERT INTO watch_history (user_id,video_id,position_seconds)
 SELECT u.id, v.id, (g%600)::int FROM generate_series(1::bigint,1000000::bigint) g
 JOIN u ON u.rn = 1+g%20000 JOIN v ON v.rn = 1+(g*7919+g/20000*977)%180000 ON CONFLICT DO NOTHING;
VACUUM ANALYZE;
