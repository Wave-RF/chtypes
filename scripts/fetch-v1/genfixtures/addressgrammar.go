package main

import (
	"encoding/json"
	"fmt"
	"net/netip"
	"regexp"
	"slices"
	"strings"
	"unicode/utf8"
)

// addressgrammar.go — the grammar of a registry address (docs/guides/fetch-v1.md
// §3, "Checked names"), and the check that no case contradicts it: an address
// that a case has asked is well formed, and a malformed one stands only where the
// case expects its refusal.

var (
	hostLabel       = regexp.MustCompile(`^[A-Za-z0-9_]([A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?$`)
	numericLabel    = regexp.MustCompile(`^([0-9]+|0[xX][0-9A-Fa-f]*)$`)
	repositoryPath  = regexp.MustCompile(`^[a-z0-9]+((\.|_|__|-+)[a-z0-9]+)*(/[a-z0-9]+((\.|_|__|-+)[a-z0-9]+)*)*$`)
	encodedOctet    = regexp.MustCompile(`%[0-9A-Fa-f]{2}`)
	addressTemplate = regexp.MustCompile(`\{[A-Za-z0-9-]+\}`)
	challengeRealm  = regexp.MustCompile(`(?i)realm="?([^",]*)`)
)

const (
	codeRefusedTarget = "CHTYPES_SOURCE_UNREACHABLE"  // a redirect that is not followed
	codeRefusedRealm  = "CHTYPES_SOURCE_UNAUTHORIZED" // a challenge that is not answered
)

func hostFits(host string) bool {
	if inner, ok := strings.CutPrefix(host, "["); ok {
		inner, closed := strings.CutSuffix(inner, "]")
		addr, err := netip.ParseAddr(inner)
		return closed && err == nil && addr.Is6() && !strings.ContainsAny(inner, ".%")
	}
	labels := strings.Split(host, ".")
	if numericLabel.MatchString(labels[len(labels)-1]) {
		addr, err := netip.ParseAddr(host)
		return err == nil && addr.Is4()
	}
	return !slices.ContainsFunc(labels, func(label string) bool { return !hostLabel.MatchString(label) })
}

// splitHost parts "<host>" or "<host>:<port>". A second colon outside brackets
// stays in the port, and makes the address malformed.
func splitHost(authority string) (host, port string, hasPort bool) {
	if end := strings.LastIndex(authority, "]"); end >= 0 {
		rest, colon := strings.CutPrefix(authority[end+1:], ":")
		if !colon {
			return authority, "", false
		}
		return authority[:end+1], rest, true
	}
	return strings.Cut(authority, ":")
}

func addressFits(address string) bool {
	scheme, authority, rest := splitAddress(address)
	control := func(r rune) bool { return r < ' ' || r == 0x7f }
	if strings.ContainsAny(authority+rest, `?#\`) || strings.ContainsFunc(address, control) {
		return false
	}
	switch scheme {
	case "file://":
		path := encodedOctet.ReplaceAllStringFunc(rest, func(octet string) string {
			var b byte
			fmt.Sscanf(octet, "%%%02x", &b)
			if b == '/' {
				b = 0
			}
			return string([]byte{b})
		})
		return authority == "" && len(path) > 1 && utf8.ValidString(path) &&
			!strings.Contains(encodedOctet.ReplaceAllString(rest, ""), "%") &&
			!strings.Contains(path, `\`) && !strings.ContainsFunc(path, control) &&
			!slices.ContainsFunc(strings.Split(path, "/"), func(part string) bool { return part == "." || part == ".." })
	case "http://", "https://":
		if strings.ContainsFunc(address, func(r rune) bool {
			return r <= ' ' || r > '~' || r == '%' || r == '@' && strings.Contains(authority, "@")
		}) {
			return false
		}
		host, port, hasPort := splitHost(authority)
		if !hostFits(host) || strings.Contains(port, ":") {
			return false
		}
		return hasPort && !usablePort(port) || repositoryPath.MatchString(strings.Trim(rest, "/")) && !strings.HasPrefix(rest, "//")
	}
	return false
}

// targetHostFits judges the host of a whole URL that a script sends; any other
// text is not for the grammar of a host.
func targetHostFits(target string) bool {
	_, authority, _ := splitAddress(target)
	if !strings.HasPrefix(target, "http://") && !strings.HasPrefix(target, "https://") || authority == "" || strings.Contains(authority, "@") {
		return true
	}
	host, _, _ := splitHost(authority)
	return hostFits(host)
}

// expand puts an address of the run's own where a case names one: over file it is
// a folder, and {BASE} is {base} with its scheme in capitals.
func expand(c Case, address string) string {
	base := "http://127.0.0.1:1/chtypes/v1"
	if !slices.ContainsFunc(c.Transports, func(transport string) bool { return transport != "file" }) {
		base = "file:///srv/chtypes/v1"
	}
	return addressTemplate.ReplaceAllStringFunc(address, func(name string) string {
		switch {
		case strings.HasPrefix(name, "{base"), strings.HasSuffix(name, "-base}"):
			return base
		case name == "{BASE}":
			scheme, rest, _ := strings.Cut(base, ":")
			return strings.ToUpper(scheme) + ":" + rest
		case name == "{server}":
			return "127.0.0.1:1"
		case strings.HasSuffix(name, "origin}"):
			return "http://127.0.0.1:1"
		}
		return name
	})
}

// refusesAddress reports whether a call is held to the refusal of an address.
func refusesAddress(code, message *string) bool {
	if code == nil || *code != codeMalformedSource || message == nil {
		return false
	}
	return slices.ContainsFunc([]string{textNoURL, textOtherScheme, textMalformed, textUser, "names no host"}, func(text string) bool { return strings.Contains(*message, text) })
}

// addressProblem returns what is wrong with the addresses of one case and its
// script against what the case expects, or "".
func addressProblem(c Case, script *HTTPScript) string {
	judge := func(where string, bases []string, code, message *string) string {
		i := slices.IndexFunc(bases, func(base string) bool { return !addressFits(expand(c, base)) })
		refused := refusesAddress(code, message)
		// A case on user information names the address in its text, or no text.
		user := i >= 0 && strings.Contains(bases[i], "@") && code != nil && *code == codeMalformedSource
		if refused && i < 0 {
			return fmt.Sprintf("case %s%s: it expects a malformed address, and every one of %q is well formed", c.ID, where, bases)
		} else if !refused && !user && i >= 0 {
			return fmt.Sprintf("case %s%s: the address %q is malformed, and the case does not expect its refusal", c.ID, where, bases[i])
		}
		return ""
	}
	bases := c.Request.Bases
	if len(bases) == 0 {
		for _, part := range strings.Split(c.Env[C.Registry.EnvBases], ",") {
			if part = strings.Trim(part, " \t\r\n"); part != "" {
				bases = append(bases, part)
			}
		}
	}
	if len(c.Request.Steps) == 0 {
		if p := judge("", bases, c.Expect.Code, c.Expect.MessageContains); p != "" {
			return p
		}
	}
	for i, step := range c.Request.Steps {
		if p := judge(fmt.Sprintf(" step %d", i), step.Bases, step.Expect.Code, step.Expect.MessageContains); p != "" {
			return p
		}
	}
	if script == nil {
		return ""
	}
	expects := func(code string) bool { return !c.Expect.OK && c.Expect.Code != nil && *c.Expect.Code == code }
	for _, routes := range [][]httpRoute{script.Routes, script.SecondOriginRoutes, script.SecureOriginRoutes} {
		for _, route := range routes {
			for _, resp := range route.Responses {
				if to := resp.Headers["Location"]; !targetHostFits(expand(c, to)) && !expects(codeRefusedTarget) {
					return fmt.Sprintf("case %s: the host of the Location %q is malformed, and the case does not expect its refusal", c.ID, to)
				}
				for _, m := range challengeRealm.FindAllStringSubmatch(resp.Headers["WWW-Authenticate"], -1) {
					if !targetHostFits(expand(c, m[1])) && !expects(codeRefusedRealm) {
						return fmt.Sprintf("case %s: the host of the realm %q is malformed, and the case does not expect its refusal", c.ID, m[1])
					}
				}
			}
		}
	}
	return ""
}

func checkAddresses(cases []Case, names checkedNames, fs *FileSet) {
	for _, row := range names.Addresses {
		if addressFits(row.Text) != row.Allowed {
			panic(fmt.Sprintf("genfixtures: the checked-names row %s says allowed %v of %q, and the grammar says the opposite", row.ID, row.Allowed, row.Text))
		}
		scheme, authority, _ := splitAddress(row.Text)
		_, port, hasPort := splitHost(authority)
		if row.Allowed && row.Unreachable != (scheme != "file://" && hasPort && !usablePort(port)) {
			panic(fmt.Sprintf("genfixtures: the checked-names row %s says unreachable %v of %q, and the port says the opposite", row.ID, row.Unreachable, row.Text))
		}
	}
	for _, c := range cases {
		var script *HTTPScript
		if c.HTTPScript != nil {
			script = new(HTTPScript)
			if err := json.Unmarshal(fs.files["http/"+*c.HTTPScript+".json"], script); err != nil {
				panic(fmt.Sprintf("genfixtures: case %q's script: %v", c.ID, err))
			}
		}
		if p := addressProblem(c, script); p != "" {
			panic("genfixtures: " + p)
		}
	}
}
