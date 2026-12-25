package main

import "strings"

// retryaftercases.go — what a Retry-After asks for (docs/guides/fetch-v1.md
// §7), value by value, and the answer's own Date where a date is read against
// it. A case fixes the whole wait: a value within the budget is waited for as it
// is, one past it ends the request with no wait and no other request, and one
// that cannot be read leaves the table's own wait, after which the request
// succeeds. So a client that waits longer, shorter or not at all fails, and so
// does one that ends early or raises an error of its own.

const (
	dateLongPast  = "Thu, 01 Jan 1970 00:00:00 GMT"
	dateYearOne   = "Mon, 01 Jan 0001 00:00:00 GMT"
	dateLast      = "Fri, 31 Dec 9999 23:59:59 GMT" // the last a four-digit year has
	dateLongYear  = "Fri, 31 Dec 999999999999 23:59:59 GMT"
	dateLongHour  = "Wed, 21 Oct 2037 18446744073709551615:28:00 GMT"
	dateDay99     = "Fri, 99 Jan 2037 00:00:00 GMT"
	dateDay99Sum  = "Thu, 09 Apr 2037 00:00:00 GMT" // 98 days after 1 January
	dateTime99    = "Thu, 01 Jan 2037 99:99:99 GMT"
	dateTime99Sum = "Mon, 05 Jan 2037 04:40:39 GMT" // 99 hours, 99 minutes and 99 seconds after midnight
)

func buildRetryAfterCases(fs *FileSet) []Case {
	tree := NewTree("retry-after")
	live := buildFullIndex(tree, "26.12.1.1", "20261201.000001", "lts", []string{"26.12", "26.12.1", "26.12.1.1"})["linux-arm64"]
	flushTrees(fs, tree)
	const tagPath = "/v2/chtypes/v1/manifests/26.12"

	var cases []Case
	// add scripts the tag's answers, then the tree's. waits are the client's; one
	// whose request ends after the last scripted answer has a code.
	add := func(id string, answers []httpResponse, waits []float64, code string) {
		requests := len(answers)
		if code == "" {
			answers = append(answers, httpResponse{FromTree: true})
		}
		fs.Put("http/"+id+".json", canonicalJSON(HTTPScript{Schema: 1, ID: id, Tree: tree.Name,
			Routes: []httpRoute{{Method: "GET", Path: tagPath, Responses: answers}}, SecondOriginRoutes: []httpRoute{}}))
		c := newCase(id, tree.Name, "http")
		c.HTTPScript = strp(id)
		c.Request.Spelling = "26.12"
		c.Expect.Sleeps = waits
		if code == "" {
			c.Expect.OK = true
			c.Expect.Version = strp(live.Predicate.ClickHouseVersion)
			c.Expect.Build = strp(live.Predicate.Build)
			c.Expect.Manifest = strp(live.ManifestDesc.Digest)
			c.Expect.LibrarySHA256 = strp(live.Predicate.LibrarySHA256)
			c.Expect.SignedBy = signedBy(testKey)
		} else {
			c.Expect.OK = false
			c.Expect.Code = strp(code)
			c.Expect.Requests.Max = intp(requests)
		}
		cases = append(cases, c)
	}
	asks := func(value string) httpResponse {
		return httpResponse{Status: intp(503), Headers: map[string]string{"Retry-After": value}}
	}
	// dated is a 503 with a Date of the case's own in place of the server's.
	dated := func(date, value string) httpResponse {
		return httpResponse{RawHead: strp("HTTP/1.1 503 Service Unavailable\r\nDate: " + date + "\r\nRetry-After: " + value +
			"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")}
	}
	const unreachable = "CHTYPES_SOURCE_UNREACHABLE"
	table := []float64{4}  // a value that cannot be read
	refused := []float64{} // one past the budget

	for _, v := range []struct {
		id, value string
		waits     []float64
	}{
		// The budget after a first attempt is 4+8+16+32 seconds.
		{"at-budget", "60", []float64{60}},
		{"one-past-budget", "61", refused},
		// Two numbers of seconds far past the budget.
		{"number-over-nanoseconds", "9223372037", refused},
		{"number-over-nanoseconds-wrapped", "18446744074", refused},
		{"number-over-64-bits", "18446744073709551616", refused},
		{"number-of-5000-digits", strings.Repeat("9", 5000), refused},
		{"negative-over-64-bits", "-18446744073709551616", table},
		{"text", "soon", table},
		{"date-long-past", dateLongPast, []float64{0}},
		{"date-year-one", dateYearOne, []float64{0}},
		{"date-year-9999", dateLast, refused},
		{"date-year-of-12-digits", dateLongYear, table},
		{"date-hour-over-64-bits", dateLongHour, table},
		{"date-day-99", dateDay99, table},
		{"date-time-99", dateTime99, table},
	} {
		code := ""
		if len(v.waits) == 0 {
			code = unreachable
		}
		add("retry-after-"+v.id, []httpResponse{asks(v.value)}, v.waits, code)
	}

	// Unreadable at every attempt: every retry is made, with the table's waits.
	add("retry-after-unreadable-every-time",
		[]httpResponse{asks(dateLongYear), asks(dateLongHour), asks(dateDay99), asks(dateTime99), asks("soon")},
		[]float64{4, 8, 16, 32}, unreachable)

	// The answer's Date is what a date is read against, however far from the
	// clock it is, and never what a number is read against.
	for _, v := range []struct {
		id, date, value string
		waits           []float64
	}{
		{"long-past", dateLongPast, "Thu, 01 Jan 1970 00:00:07 GMT", []float64{7}},
		{"long-past-and-year-9999", dateLongPast, dateLast, refused},
		{"year-9999", "Fri, 31 Dec 9999 23:59:50 GMT", dateLast, []float64{9}},
		{"year-9999-and-long-past", dateLast, dateLongPast, []float64{0}},
		// A Date that cannot be read is none, and the clock stands for it.
		{"text", "soon", dateLast, refused},
		{"text-and-long-past", "soon", dateLongPast, []float64{0}},
		{"text-and-seconds", "soon", "2", []float64{2}},
		{"year-of-12-digits", dateLongYear, dateLast, refused},
		{"year-of-12-digits-and-long-past", dateLongYear, dateLongPast, []float64{0}},
		{"hour-over-64-bits", dateLongHour, dateLast, refused},
		{"hour-over-64-bits-and-long-past", dateLongHour, dateLongPast, []float64{0}},
		{"day-99", dateDay99, dateDay99Sum, refused},
		{"time-99", dateTime99, dateTime99Sum, refused},
	} {
		code := ""
		if len(v.waits) == 0 {
			code = unreachable
		}
		add("retry-after-beside-date-"+v.id, []httpResponse{dated(v.date, v.value)}, v.waits, code)
	}
	return cases
}
