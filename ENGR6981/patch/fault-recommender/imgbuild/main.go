// imgbuild turns a static binary into a container image and pushes it, with
// no Docker daemon and no root: the image is assembled in memory with
// go-containerregistry and streamed to the registry.
//
// The image matches the checkout agent's Dockerfile (FROM scratch, CA roots,
// the binary, USER 1000:1000, EXPOSE 5050 8080, ENTRYPOINT the binary).
//
//	imgbuild -binary /work/checkoutservice -as /checkoutservice \
//	         -target ghcr.io/pauriccarr/engr-checkout-agent:abc123 -tag fault-gen
//
// Registry login comes from REGISTRY_USER / REGISTRY_TOKEN (falls back to
// GITHUB_TOKEN). Prints {"digest": ..., "refs": [...]} on success.
package main

import (
	"archive/tar"
	"bytes"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"os"
	"strings"
	"time"

	"github.com/google/go-containerregistry/pkg/authn"
	"github.com/google/go-containerregistry/pkg/name"
	v1 "github.com/google/go-containerregistry/pkg/v1"
	"github.com/google/go-containerregistry/pkg/v1/empty"
	"github.com/google/go-containerregistry/pkg/v1/mutate"
	"github.com/google/go-containerregistry/pkg/v1/remote"
	"github.com/google/go-containerregistry/pkg/v1/tarball"
)

type multi []string

func (m *multi) String() string     { return strings.Join(*m, ",") }
func (m *multi) Set(s string) error { *m = append(*m, s); return nil }

func main() {
	binary := flag.String("binary", "", "static binary to put in the image")
	as := flag.String("as", "/checkoutservice", "path of the binary in the image (also the entrypoint)")
	certs := flag.String("certs", "/etc/ssl/certs/ca-certificates.crt", "CA bundle to include (empty = none)")
	target := flag.String("target", "", "image reference to push, e.g. ghcr.io/owner/name:tag")
	user := flag.String("user", "1000:1000", "USER")
	insecure := flag.Bool("insecure", false, "plain HTTP registry (tests only)")
	var tags, ports multi
	flag.Var(&tags, "tag", "extra tag on the same repository (repeatable)")
	flag.Var(&ports, "port", "EXPOSE port/proto (repeatable), default 5050/tcp and 8080/tcp")
	flag.Parse()
	if *binary == "" || *target == "" {
		fail("need -binary and -target")
	}
	if len(ports) == 0 {
		ports = multi{"5050/tcp", "8080/tcp"}
	}

	layer, err := buildLayer(*binary, strings.TrimPrefix(*as, "/"), *certs)
	if err != nil {
		fail("layer: %v", err)
	}
	img, err := mutate.Append(empty.Image, mutate.Addendum{Layer: layer,
		History: v1.History{CreatedBy: "fault-recommender imgbuild", Created: v1.Time{Time: time.Now()}}})
	if err != nil {
		fail("image: %v", err)
	}
	cf, err := img.ConfigFile()
	if err != nil {
		fail("config: %v", err)
	}
	cfg := cf.Config
	cfg.Entrypoint = []string{*as}
	cfg.User = *user
	cfg.Env = []string{"PATH=/"}
	cfg.ExposedPorts = map[string]struct{}{}
	for _, p := range ports {
		cfg.ExposedPorts[p] = struct{}{}
	}
	cfg.Labels = map[string]string{"org.opencontainers.image.description": "checkout agent built by fault-recommender"}
	if img, err = mutate.Config(img, cfg); err != nil {
		fail("config: %v", err)
	}
	cf2, _ := img.ConfigFile()
	cf2.OS, cf2.Architecture = "linux", "amd64"
	if img, err = mutate.ConfigFile(img, cf2); err != nil {
		fail("config: %v", err)
	}

	opts := []name.Option{}
	if *insecure {
		opts = append(opts, name.Insecure)
	}
	ref, err := name.ParseReference(*target, opts...)
	if err != nil {
		fail("target: %v", err)
	}
	ropts := []remote.Option{}
	tok := os.Getenv("REGISTRY_TOKEN")
	if tok == "" {
		tok = os.Getenv("GITHUB_TOKEN")
	}
	if tok != "" {
		u := os.Getenv("REGISTRY_USER")
		if u == "" {
			u = "x-access-token"
		}
		ropts = append(ropts, remote.WithAuth(&authn.Basic{Username: u, Password: tok}))
	}
	if err := remote.Write(ref, img, ropts...); err != nil {
		fail("push %s: %v", ref, err)
	}
	refs := []string{ref.String()}
	for _, t := range tags {
		tr := ref.Context().Tag(t)
		if err := remote.Tag(tr, img, ropts...); err != nil {
			fail("tag %s: %v", tr, err)
		}
		refs = append(refs, tr.String())
	}
	d, _ := img.Digest()
	_ = json.NewEncoder(os.Stdout).Encode(map[string]any{"digest": d.String(),
		"refs": refs, "pinned": ref.Context().Digest(d.String()).String()})
}

func buildLayer(binary, as, certs string) (v1.Layer, error) {
	var buf bytes.Buffer
	tw := tar.NewWriter(&buf)
	now := time.Now()
	add := func(path string, mode int64, data []byte) error {
		dir := ""
		for _, part := range strings.Split(path, "/")[:len(strings.Split(path, "/"))-1] {
			dir += part + "/"
			if err := tw.WriteHeader(&tar.Header{Typeflag: tar.TypeDir, Name: dir, Mode: 0o755, ModTime: now}); err != nil {
				return err
			}
		}
		if err := tw.WriteHeader(&tar.Header{Typeflag: tar.TypeReg, Name: path, Mode: mode, Size: int64(len(data)), ModTime: now}); err != nil {
			return err
		}
		_, err := tw.Write(data)
		return err
	}
	if certs != "" {
		b, err := os.ReadFile(certs)
		if err != nil {
			return nil, err
		}
		if err := add("etc/ssl/certs/ca-certificates.crt", 0o644, b); err != nil {
			return nil, err
		}
	}
	b, err := os.ReadFile(binary)
	if err != nil {
		return nil, err
	}
	if err := add(as, 0o755, b); err != nil {
		return nil, err
	}
	if err := tw.Close(); err != nil {
		return nil, err
	}
	data := buf.Bytes()
	return tarball.LayerFromOpener(func() (io.ReadCloser, error) { return io.NopCloser(bytes.NewReader(data)), nil })
}

func fail(f string, a ...any) {
	fmt.Fprintf(os.Stderr, "imgbuild: "+f+"\n", a...)
	os.Exit(1)
}
