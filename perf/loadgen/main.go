// load: stdlib-only closed-loop HTTP load generator.
// usage: load -c 32 -d 10s [-H 'K: V'] URL...   (URLs are cycled round-robin per worker)
package main

import (
	"flag"
	"fmt"
	"io"
	"net/http"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

func main() {
	c := flag.Int("c", 32, "concurrency")
	d := flag.Duration("d", 10*time.Second, "duration")
	hdr := flag.String("H", "", "extra header K: V")
	label := flag.String("l", "", "label")
	flag.Parse()
	urls := flag.Args()
	tr := &http.Transport{MaxIdleConnsPerHost: *c, MaxConnsPerHost: *c}
	cl := &http.Client{Transport: tr, Timeout: 60 * time.Second}
	var mu sync.Mutex
	var lat []time.Duration
	var errs, bytes int64
	codes := map[int]int{}
	stop := time.Now().Add(*d)
	var wg sync.WaitGroup
	start := time.Now()
	for w := 0; w < *c; w++ {
		wg.Add(1)
		go func(w int) {
			defer wg.Done()
			local := make([]time.Duration, 0, 4096)
			lc := map[int]int{}
			for i := w; time.Now().Before(stop); i++ {
				req, _ := http.NewRequest("GET", urls[i%len(urls)], nil)
				if *hdr != "" {
					k, v, _ := strings.Cut(*hdr, ": ")
					req.Header.Set(k, v)
				}
				t := time.Now()
				resp, err := cl.Do(req)
				if err != nil {
					atomic.AddInt64(&errs, 1)
					continue
				}
				n, _ := io.Copy(io.Discard, resp.Body)
				resp.Body.Close()
				local = append(local, time.Since(t))
				atomic.AddInt64(&bytes, n)
				lc[resp.StatusCode]++
			}
			mu.Lock()
			lat = append(lat, local...)
			for k, v := range lc {
				codes[k] += v
			}
			mu.Unlock()
		}(w)
	}
	wg.Wait()
	el := time.Since(start)
	sort.Slice(lat, func(i, j int) bool { return lat[i] < lat[j] })
	p := func(q float64) time.Duration {
		if len(lat) == 0 {
			return 0
		}
		return lat[int(float64(len(lat)-1)*q)]
	}
	fmt.Printf("%-28s c=%-3d n=%-7d rps=%-9.1f p50=%-10v p95=%-10v p99=%-10v max=%-10v KB/req=%-6.1f err=%d codes=%v\n",
		*label, *c, len(lat), float64(len(lat))/el.Seconds(), p(.5).Round(10*time.Microsecond), p(.95).Round(10*time.Microsecond), p(.99).Round(10*time.Microsecond), p(1).Round(10*time.Microsecond), float64(bytes)/1024/float64(max(len(lat), 1)), errs, codes)
}
