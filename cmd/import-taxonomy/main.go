// Command import-taxonomy fills OpenFauna with the species, English names and
// locale names of a BirdNET+ Taxonomy CSV, for every scientific name listed in
// the label manifests, and records reviewed rename pairs as aliases.
//
// Contract:
//
//   - Add-only. An existing metadata record, en.json entry or locale value is
//     never changed. The one exception is that locale cells stored under an
//     alias key are merged into the canonical key (see mergeAliasCells).
//   - Idempotent and resumable. A second run with the same inputs changes no
//     byte, and a run interrupted between file writes is completed by rerunning
//     it: en.json and aliases.json, the files whose state decides what a rerun
//     does, are written last.
//   - Species rows only. Rows of any other record_type, such as sound classes,
//     get no record and no name.
//   - Exact scientific-name matches only. A label known to the taxonomy only as
//     an alias of another record stays unresolved.
//
// Cells listed in data/validation/taxonomy_exclusions.json (locale, scientific
// name, wrong value, reason) are never imported while the taxonomy still has
// the listed value (compared case-insensitively); a listed entry the taxonomy
// no longer matches is reported on every run. scripts/validate.py fails when a
// listed value is present in the data. Persian names it adds are written with
// the joiner forms listed in data/validation/fa_zwnj_tokens.json.
//
// The English name is the common_name column alone. When it is empty, contains
// an en or em dash, or is excluded, the scientific name becomes the English
// name and the species still gets its locale names. Regional English columns
// (common_name_en_UK and the like) are skipped.
//
// Targets are the union of the scientific names in data/validation/labels/*.txt,
// one name per line (the text before the first "_" of a model label, or the
// whole line for class labels). Regenerate a manifest from a model label file
// with: sed 's/_.*//' <labels.txt> | LC_ALL=C sort -u
//
// Rename files are tab-separated without a header. Column 0 is the geomodel
// scientific name and column 1 the model label; lines starting with # and blank
// lines are ignored. The alias is written as model label -> geomodel name.
package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/csv"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/tphakala/openfauna/internal/dataset"
)

const (
	speciesRecordType = "species"
	enLocale          = "en"
)

var requiredColumns = []string{"scientific_name", "common_name", "taxon_group", "record_type", "inat_id", "wikidata_qid"}

// lowercaseLocales use a lowercase initial for species names.
var lowercaseLocales = map[string]bool{"fi": true, "sv": true, "no": true, "pl": true}

type stringList []string

func (l *stringList) String() string     { return strings.Join(*l, ",") }
func (l *stringList) Set(v string) error { *l = append(*l, v); return nil }

// taxon is one species row of the taxonomy CSV.
type taxon struct {
	sci, common, group, recType, inat, qid string
	names                                  map[string]string // locale file stem -> name
}

// renamePair is one row of a rename file.
type renamePair struct{ geo, model string }

// state is the part of data/ the importer changes.
type state struct {
	meta    map[string]dataset.SpeciesRecord
	aliases map[string]string
	locales map[string]map[string]string
}

func (s *state) clone() *state {
	c := &state{
		meta:    make(map[string]dataset.SpeciesRecord, len(s.meta)),
		aliases: make(map[string]string, len(s.aliases)),
		locales: make(map[string]map[string]string, len(s.locales)),
	}
	for k, v := range s.meta {
		c.meta[k] = v
	}
	for k, v := range s.aliases {
		c.aliases[k] = v
	}
	for loc, m := range s.locales {
		cm := make(map[string]string, len(m))
		for k, v := range m {
			cm[k] = v
		}
		c.locales[loc] = cm
	}
	return c
}

func main() {
	taxonomyPath := flag.String("taxonomy", "", "Path to BirdNET_Taxonomy_<version>.csv (required)")
	var renames stringList
	flag.Var(&renames, "renames", "Rename TSV, geomodel name then model label (repeatable)")
	dataDir := flag.String("data", "data", "OpenFauna data directory")
	labelsDir := flag.String("labels", "data/validation/labels", "Directory of label manifests (*.txt)")
	exclusionsPath := flag.String("exclusions", "data/validation/taxonomy_exclusions.json", "JSON list of known-wrong taxonomy cells that are never imported")
	zwnjPath := flag.String("fa-zwnj", "data/validation/fa_zwnj_tokens.json", "JSON map of Persian tokens to their zero-width non-joiner form, applied to imported fa names")
	dryRun := flag.Bool("dry-run", false, "Report what would change without writing")
	flag.Parse()

	if *taxonomyPath == "" {
		log.Fatal("-taxonomy is required")
	}
	if err := run(*taxonomyPath, renames, *dataDir, *labelsDir, *exclusionsPath, *zwnjPath, *dryRun); err != nil {
		log.Fatal(err)
	}
}

func run(taxonomyPath string, renameFiles []string, dataDir, labelsDir, exclusionsPath, zwnjPath string, dryRun bool) error {
	s, err := loadState(dataDir)
	if err != nil {
		return err
	}
	aliasesBefore := len(s.aliases)

	excl, err := loadExclusions(exclusionsPath)
	if err != nil {
		return err
	}
	if err := excl.validate(s.locales); err != nil {
		return err
	}
	fa, err := loadZWNJTokens(zwnjPath)
	if err != nil {
		return err
	}
	targets, err := loadTargets(labelsDir)
	if err != nil {
		return err
	}
	tax, sum, err := loadTaxonomy(taxonomyPath)
	if err != nil {
		return err
	}
	var pairs []renamePair
	for _, f := range renameFiles {
		p, err := loadRenames(f)
		if err != nil {
			return err
		}
		pairs = append(pairs, p...)
	}

	if err := applyRenames(s, pairs); err != nil {
		return err
	}
	merged := mergeAliasCells(s, fa, excl)
	rep := importSpecies(s, tax, targets, excl, fa)

	fmt.Printf("taxonomy sha256 %x (%d rows)\n", sum, len(tax))
	fmt.Printf("targets: %d\n", len(targets))
	fmt.Printf("aliases: %d -> %d\n", aliasesBefore, len(s.aliases))
	fmt.Printf("alias cells merged: %d (%d equal, %d case only, %d moved, %d replaced an echo, %d echo dropped, %d excluded, %d conflicts)\n",
		merged.total(), merged.equal, merged.caseOnly, merged.moved, merged.echoReplaced, merged.echoDropped, merged.excluded, len(merged.conflicts))
	for _, line := range merged.conflicts {
		fmt.Printf("alias cell dropped, canonical kept: %s\n", line)
	}
	fmt.Printf("metadata records added: %d\n", rep.metaAdded)
	fmt.Printf("English names added: %d\n", rep.namesAdded)
	fmt.Printf("locale values added: %d\n", rep.localeValues)
	for _, f := range rep.sciFallback {
		fmt.Printf("English name set to the scientific name (%s): %s\n", f.reason, f.name)
	}
	for _, line := range excl.mismatches(tax) {
		fmt.Printf("exclusion does not match the taxonomy, update or remove it: %s\n", line)
	}
	if dryRun {
		fmt.Println("dry run: nothing written")
		return nil
	}
	return writeState(dataDir, s)
}

func loadJSONFile(path string, v any) error {
	b, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	if err := json.Unmarshal(b, v); err != nil {
		return fmt.Errorf("parse %s: %w", path, err)
	}
	return nil
}

func loadState(dataDir string) (*state, error) {
	s := &state{aliases: map[string]string{}, locales: map[string]map[string]string{}}
	var err error
	if s.meta, err = dataset.LoadMetadata(filepath.Join(dataDir, "metadata.json")); err != nil {
		return nil, err
	}
	if err := loadJSONFile(filepath.Join(dataDir, "aliases.json"), &s.aliases); err != nil {
		return nil, err
	}
	paths, err := filepath.Glob(filepath.Join(dataDir, "locales", "*.json"))
	if err != nil {
		return nil, err
	}
	for _, p := range paths {
		m := map[string]string{}
		if err := loadJSONFile(p, &m); err != nil {
			return nil, err
		}
		s.locales[strings.TrimSuffix(filepath.Base(p), ".json")] = m
	}
	if s.locales[enLocale] == nil {
		return nil, fmt.Errorf("%s/locales/en.json is missing", dataDir)
	}
	return s, nil
}

func loadTargets(dir string) ([]string, error) {
	paths, err := filepath.Glob(filepath.Join(dir, "*.txt"))
	if err != nil {
		return nil, err
	}
	if len(paths) == 0 {
		return nil, fmt.Errorf("no label manifests in %s", dir)
	}
	seen := map[string]bool{}
	for _, p := range paths {
		b, err := os.ReadFile(p)
		if err != nil {
			return nil, err
		}
		for _, line := range strings.Split(string(b), "\n") {
			if line = strings.TrimSpace(line); line != "" {
				seen[line] = true
			}
		}
	}
	return sortedKeys(seen), nil
}

func loadRenames(path string) ([]renamePair, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var pairs []renamePair
	for i, line := range strings.Split(string(b), "\n") {
		line = strings.TrimRight(line, "\r")
		if strings.TrimSpace(line) == "" || strings.HasPrefix(line, "#") {
			continue
		}
		cols := strings.Split(line, "\t")
		if len(cols) < 2 {
			return nil, fmt.Errorf("%s:%d: want at least 2 tab-separated columns", path, i+1)
		}
		pairs = append(pairs, renamePair{geo: strings.TrimSpace(cols[0]), model: strings.TrimSpace(cols[1])})
	}
	return pairs, nil
}

// localeStem maps a taxonomy column suffix to a locale file stem: es_EC to es_ec,
// zh-CN to zh_cn.
func localeStem(suffix string) string {
	return strings.ToLower(strings.ReplaceAll(suffix, "-", "_"))
}

func loadTaxonomy(path string) (map[string]taxon, [sha256.Size]byte, error) {
	var sum [sha256.Size]byte
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, sum, err
	}
	sum = sha256.Sum256(b)
	b = bytes.TrimPrefix(b, []byte("\xef\xbb\xbf"))
	rows, err := csv.NewReader(bytes.NewReader(b)).ReadAll()
	if err != nil {
		return nil, sum, fmt.Errorf("read %s: %w", path, err)
	}
	if len(rows) == 0 {
		return nil, sum, fmt.Errorf("%s is empty", path)
	}
	type localeCol struct {
		stem string
		idx  int
	}
	col := map[string]int{}
	stemHeader := map[string]string{}
	var localeCols []localeCol
	for i, h := range rows[0] {
		if _, dup := col[h]; dup {
			return nil, sum, fmt.Errorf("%s: duplicate column %q", path, h)
		}
		col[h] = i
		suffix, ok := strings.CutPrefix(h, "common_name_")
		if !ok || suffix == "alt" || suffix == "aliases" {
			continue
		}
		stem := localeStem(suffix)
		// The English name comes from the common_name column alone, the only
		// English cell the exclusion list, the dash rule and the scientific-name
		// fallback apply to. OpenFauna's regional English files (en_uk, en_us,
		// en_nz) are small curated override sets, and a regional column would
		// otherwise be imported into them as an ordinary locale.
		if stem == enLocale || strings.HasPrefix(stem, enLocale+"_") {
			continue
		}
		if first, dup := stemHeader[stem]; dup {
			return nil, sum, fmt.Errorf("%s: columns %q and %q both map to locale %q", path, first, h, stem)
		}
		stemHeader[stem] = h
		localeCols = append(localeCols, localeCol{stem, i})
	}
	for _, name := range requiredColumns {
		if _, ok := col[name]; !ok {
			return nil, sum, fmt.Errorf("%s has no %q column", path, name)
		}
	}
	tax := make(map[string]taxon, len(rows))
	for _, r := range rows[1:] {
		t := taxon{
			sci:     strings.TrimSpace(r[col["scientific_name"]]),
			common:  strings.TrimSpace(r[col["common_name"]]),
			group:   strings.TrimSpace(r[col["taxon_group"]]),
			recType: strings.TrimSpace(r[col["record_type"]]),
			inat:    strings.TrimSpace(r[col["inat_id"]]),
			qid:     strings.TrimSpace(r[col["wikidata_qid"]]),
			names:   map[string]string{},
		}
		if t.sci == "" {
			continue
		}
		if _, dup := tax[t.sci]; dup {
			return nil, sum, fmt.Errorf("%s: duplicate scientific_name %q", path, t.sci)
		}
		for _, lc := range localeCols {
			if v := strings.TrimSpace(r[lc.idx]); v != "" {
				t.names[lc.stem] = v
			}
		}
		tax[t.sci] = t
	}
	return tax, sum, nil
}

func hasDash(s string) bool { return strings.ContainsAny(s, "\u2013\u2014") }

// applyRenames records each pair as the alias model -> geomodel. Pairs are
// checked in order against the alias map as already extended by earlier pairs,
// and s is left unchanged unless every pair passes, so the alias map stays a
// single-hop function (no chain, no double target).
func applyRenames(s *state, pairs []renamePair) error {
	work := s.clone()
	before := s.aliases
	for i, p := range pairs {
		g, m := p.geo, p.model
		where := fmt.Sprintf("rename %d (%q -> %q)", i+1, m, g)
		if g == "" || m == "" {
			return fmt.Errorf("%s: empty name", where)
		}
		if m == g || before[g] == m {
			continue
		}
		if work.aliases[g] == m {
			return fmt.Errorf("%s: contradicts an earlier row of this run", where)
		}
		if t, ok := work.aliases[m]; ok && t != g {
			return fmt.Errorf("%s: model name already aliases %q", where, t)
		}
		if _, ok := work.aliases[g]; ok {
			return fmt.Errorf("%s: geomodel name is itself an alias key", where)
		}
		for k, v := range work.aliases {
			if v == m && !strings.HasPrefix(k, "_") {
				return fmt.Errorf("%s: model name is the target of alias %q", where, k)
			}
		}
		en := work.locales[enLocale]
		if _, ok := en[g]; !ok {
			return fmt.Errorf("%s: geomodel name is not an en.json key", where)
		}
		work.aliases[m] = g
	}
	*s = *work
	return nil
}

// mergeReport counts the locale cells mergeAliasCells found under alias keys,
// by outcome. conflicts lists each dropped cell whose name differs from the
// canonical one by more than letter case.
type mergeReport struct {
	equal, caseOnly, moved, echoReplaced, echoDropped, excluded int
	conflicts                                                   []string
}

func (r mergeReport) total() int {
	return r.equal + r.caseOnly + r.moved + r.echoReplaced + r.echoDropped + r.excluded + len(r.conflicts)
}

// mergeAliasCells folds every locale cell stored under an alias key into the
// alias's canonical key and deletes it, so that no alias key is a locale entry.
// Aliases are taken in sorted order, which decides the outcome when two aliases
// of one canonical name both have a cell and the canonical has none. An alias
// whose target is empty or itself an alias key (a chain or a self alias) is
// left alone; scripts/validate.py reports its cells. A moved or replacing fa
// value is normalized with fa first, and a value excl lists for the canonical
// name is dropped.
func mergeAliasCells(s *state, fa zwnjTokens, excl exclusions) mergeReport {
	var rep mergeReport
	for _, alias := range sortedKeys(s.aliases) {
		canonical := s.aliases[alias]
		if _, chained := s.aliases[canonical]; chained || canonical == "" || strings.HasPrefix(alias, "_") {
			continue
		}
		mergeEntry(s, canonical, alias, fa, excl, &rep)
	}
	return rep
}

// mergeEntry folds the locale entries of m into g and deletes m. In en the
// value of g stays. In every other locale a value only m has is moved over,
// unless it is empty or merely echoes a scientific or English name of the pair; when both
// have a value, m's replaces g's only if g's is such an echo and m's is not.
// A value of m that excl lists for g is dropped.
func mergeEntry(s *state, g, m string, fa zwnjTokens, excl exclusions, rep *mergeReport) {
	echoes := []string{g, m}
	for _, k := range []string{g, m} {
		if v, ok := s.locales[enLocale][k]; ok {
			echoes = append(echoes, v)
		}
	}
	isEcho := func(v string) bool {
		if strings.TrimSpace(v) == "" {
			return true
		}
		for _, e := range echoes {
			if strings.EqualFold(v, e) {
				return true
			}
		}
		return false
	}
	for _, loc := range sortedKeys(s.locales) {
		entries := s.locales[loc]
		mv, ok := entries[m]
		if !ok {
			continue
		}
		delete(entries, m)
		if loc == enLocale {
			continue
		}
		raw := mv
		if loc == faLocale {
			mv = fa.normalize(mv)
		}
		gv, has := entries[g]
		switch {
		case excl.matches(loc, g, raw) || excl.matches(loc, g, mv):
			rep.excluded++
		case !has && isEcho(mv):
			rep.echoDropped++
		case !has:
			entries[g] = mv
			rep.moved++
		case gv == mv:
			rep.equal++
		case strings.EqualFold(gv, mv):
			rep.caseOnly++
		case isEcho(gv) && !isEcho(mv):
			entries[g] = mv
			rep.echoReplaced++
		default:
			rep.conflicts = append(rep.conflicts, fmt.Sprintf("%s: %q %q dropped, %q keeps %q", loc, m, mv, g, gv))
		}
	}
}

// exclusion records a taxonomy cell known to be wrong, with the wrong value and why.
type exclusion struct {
	Value  string `json:"value"`
	Reason string `json:"reason"`
}

// exclusions maps locale stem, then scientific name, to a cell that is not
// imported while the taxonomy still has that value. An excluded English cell is
// replaced by the scientific name.
type exclusions map[string]map[string]exclusion

// validate rejects an entry for a locale without a data file, so a typo in the
// list cannot silently stop excluding, a locale whose list is null, and an
// entry without a reason or a value.
// Taxonomy cells are trimmed, so a padded value could never match.
func (e exclusions) validate(locales map[string]map[string]string) error {
	for loc, cells := range e {
		if _, ok := locales[loc]; !ok {
			return fmt.Errorf("exclusions: locale %q has no data file", loc)
		}
		if cells == nil {
			return fmt.Errorf("exclusions: locale %q is not an object", loc)
		}
		for sci, x := range cells {
			if strings.TrimSpace(x.Value) == "" || strings.TrimSpace(x.Reason) == "" {
				return fmt.Errorf("exclusions: %s %q needs a value and a reason", loc, sci)
			}
			if x.Value != strings.TrimSpace(x.Value) {
				return fmt.Errorf("exclusions: %s %q has a value with leading or trailing whitespace", loc, sci)
			}
		}
	}
	return nil
}

// matches reports whether the cell value is the listed one. Values compare
// case-insensitively because a listed value may be the form lowercaseInitial
// produced, and an entry stops applying once upstream changes the cell.
func (e exclusions) matches(loc, sci, value string) bool {
	x, ok := e[loc][sci]
	return ok && strings.EqualFold(x.Value, value)
}

// mismatches lists the entries whose taxonomy cell is non-empty and differs from
// the listed value. A missing row or an empty cell is not a mismatch: such an
// entry only serves the validate.py check.
func (e exclusions) mismatches(tax map[string]taxon) []string {
	var out []string
	for _, loc := range sortedKeys(e) {
		for _, sci := range sortedKeys(e[loc]) {
			t, ok := tax[sci]
			if !ok {
				continue
			}
			up := t.names[loc]
			if loc == enLocale {
				up = t.common
			}
			if listed := e[loc][sci].Value; up != "" && !strings.EqualFold(up, listed) {
				out = append(out, fmt.Sprintf("%s %q: listed %q, taxonomy has %q", loc, sci, listed, up))
			}
		}
	}
	return out
}

func loadExclusions(path string) (exclusions, error) {
	var doc struct {
		Exclude exclusions `json:"exclude"`
	}
	if err := loadJSONFile(path, &doc); err != nil {
		return nil, err
	}
	if doc.Exclude == nil {
		return nil, fmt.Errorf("%s: no \"exclude\" object", path)
	}
	return doc.Exclude, nil
}

type importReport struct {
	metaAdded, namesAdded, localeValues int
	sciFallback                         []fallback
}

// fallback is a species whose English name became its scientific name for the
// given reason.
type fallback struct{ name, reason string }

type rank struct{ class, order, family string }

// genusRanks maps a genus to its single (class, order, family) among records
// that have a family. A genus with more than one distinct triple is left out.
func genusRanks(meta map[string]dataset.SpeciesRecord) map[string]rank {
	ranks := map[string]rank{}
	ambiguous := map[string]bool{}
	for key, rec := range meta {
		if rec.Taxonomy.Family == "" {
			continue
		}
		genus, _, _ := strings.Cut(key, " ")
		r := rank{rec.Taxonomy.Class, rec.Taxonomy.Order, rec.Taxonomy.Family}
		if prev, ok := ranks[genus]; ok && prev != r {
			ambiguous[genus] = true
		}
		ranks[genus] = r
	}
	for g := range ambiguous {
		delete(ranks, g)
	}
	return ranks
}

// importSpecies adds, for each target (sorted and unique) that has a species row, a metadata
// record when none exists and, when the label is neither an alias key nor
// already named in en.json, its English name and the locale names that
// existing locale files lack, except the cells listed in excl. An English name
// that is empty, dashed or excluded becomes the scientific name (reported in
// sciFallback, except when excluded). Persian values are normalized with fa
// before the echo checks, and one that normalizes to nothing is skipped.
// Nothing existing is changed.
func importSpecies(s *state, tax map[string]taxon, targets []string, excl exclusions, fa zwnjTokens) importReport {
	var rep importReport
	ranks := genusRanks(s.meta)
	en := s.locales[enLocale]
	locs := sortedKeys(s.locales)
	for _, target := range targets {
		t, ok := tax[target]
		if !ok || t.recType != speciesRecordType {
			continue
		}
		if _, has := s.meta[target]; !has {
			s.meta[target] = newRecord(target, t, ranks)
			rep.metaAdded++
		}
		_, isAlias := s.aliases[target]
		if _, named := en[target]; named || isAlias {
			continue
		}
		english := t.common
		switch {
		case t.common == "":
			english = target
			rep.sciFallback = append(rep.sciFallback, fallback{target, "no English name"})
		case excl.matches(enLocale, target, t.common):
			english = target
		case hasDash(t.common):
			english = target
			rep.sciFallback = append(rep.sciFallback, fallback{target, "English name contains a dash"})
		}
		en[target] = english
		rep.namesAdded++
		for _, loc := range locs {
			v, ok := t.names[loc]
			if loc == enLocale || !ok {
				continue
			}
			if _, exists := s.locales[loc][target]; exists || excl.matches(loc, target, v) {
				continue
			}
			// Normalize before the echo checks so a stray joiner cannot hide an echo.
			if loc == faLocale {
				if v = fa.normalize(v); v == "" || excl.matches(loc, target, v) {
					continue
				}
			}
			if strings.EqualFold(v, target) || strings.EqualFold(v, t.common) || hasDash(v) {
				continue
			}
			if lowercaseLocales[loc] {
				v = lowercaseInitial(target, v)
			}
			s.locales[loc][target] = v
			rep.localeValues++
		}
	}
	return rep
}

func newRecord(sci string, t taxon, ranks map[string]rank) dataset.SpeciesRecord {
	rec := dataset.SpeciesRecord{Taxonomy: dataset.Taxonomy{Class: t.group}}
	genus, _, _ := strings.Cut(sci, " ")
	if r, ok := ranks[genus]; ok && r.class == t.group {
		rec.Taxonomy.Order, rec.Taxonomy.Family = r.order, r.family
	}
	if t.inat != "" || t.qid != "" {
		rec.Links = map[string]dataset.Link{}
		if t.inat != "" {
			rec.Links["inaturalist"] = dataset.Link{ID: t.inat}
		}
		if t.qid != "" {
			rec.Links["wikipedia"] = dataset.Link{ID: t.qid}
		}
	}
	return rec
}

// lowercaseInitial lowercases the first letter of a fi/sv/no species name,
// except for names the casing convention keeps capitalized: a Latin synonym
// (same first word as the key, or sharing its last word) and a separate-word
// genitive eponym ("Stellers sjolejon"). It reads only the key and the value.
// The casing check in scripts/validate.py (should_be_lowercase) is the gate on
// its output and applies the same rule (keeps_capital); both are tested against
// testdata/lowercase_initial.json.
func lowercaseInitial(key, value string) string {
	idx := strings.IndexFunc(value, unicode.IsLetter)
	if idx < 0 {
		return value
	}
	r, size := utf8.DecodeRuneInString(value[idx:])
	if !unicode.IsUpper(r) {
		return value
	}
	words, keyWords := strings.Split(value, " "), strings.Split(key, " ")
	if words[0] == keyWords[0] {
		return value
	}
	if len(words) > 1 {
		head := words[0]
		if words[len(words)-1] == keyWords[len(keyWords)-1] ||
			strings.HasSuffix(head, "s") || strings.HasSuffix(head, "s’") || strings.HasSuffix(head, "s'") {
			return value
		}
	}
	return value[:idx] + string(unicode.ToLower(r)) + value[idx+size:]
}

func sortedKeys[V any](m map[string]V) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

// writeState writes every changed file. Locale files other than en.json go
// first, then metadata.json, en.json and aliases.json last, so an interrupted
// run is completed by rerunning it.
func writeState(dataDir string, s *state) error {
	for _, loc := range sortedKeys(s.locales) {
		if loc == enLocale {
			continue
		}
		if err := writeIfChanged(filepath.Join(dataDir, "locales", loc+".json"), s.locales[loc]); err != nil {
			return err
		}
	}
	if err := writeIfChanged(filepath.Join(dataDir, "metadata.json"), s.meta); err != nil {
		return err
	}
	if err := writeIfChanged(filepath.Join(dataDir, "locales", enLocale+".json"), s.locales[enLocale]); err != nil {
		return err
	}
	return writeIfChanged(filepath.Join(dataDir, "aliases.json"), s.aliases)
}

func writeIfChanged(path string, v any) error {
	out, err := dataset.MarshalJSON(v)
	if err != nil {
		return err
	}
	old, err := os.ReadFile(path)
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	if bytes.Equal(old, out) {
		return nil
	}
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, out, 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}
