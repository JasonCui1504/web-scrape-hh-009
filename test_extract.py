"""
Offline tests for the scraper. No internet needed.

Run them with:      python -m unittest test_extract -v
(or double-click run_tests.bat on Windows; or `pytest test_extract.py` if you have pytest)

How these tests work: each test builds a tiny fake web page (an HTML string), runs the
real extractor on it, and checks what came out. If you change a rule in config.yaml
or the code, run these again; a failing test names the layout or rule that broke.

To add your own case: copy a test below, paste the HTML from the page that went wrong
(simplified), and assert what you expected.

Test groups:
    CardLayouts      one test per page layout (cards, one-liners, tables, lists...)
    Classification   which category a job title lands in
    Names            what counts as a person's name
    Emails           which email is given to whom
    RowsAndConfig    merging duplicates, confidence, config overrides and validation
    Links            link scoring and site boundaries
    SchoolSelection  --n/--seed, filters, --only-from
    Plumbing         login-page safety, the crawl queue, email patterns, crash-safe output
"""
import copy
import os
import tempfile
import unittest

import scraper as S

URL = "https://med.example.edu/about/leadership"
BASE_CFG = S.load_config()


def extract(html, cfg=None, url=URL):
    rules = S.Rules(cfg or BASE_CFG)
    return S.Extractor(rules).extract(html, url)


def people_by_name(res):
    return {p.name: p for p in res.people if p.name}


def page(body):
    return f"<html><head><title>t</title></head><body><nav><a href='/'>Home</a><a href='/x'>Jane Navlink</a></nav>" \
           f"<main>{body}</main><footer>Contact: meded@example.edu</footer></body></html>"


class CardLayouts(unittest.TestCase):
    def test_heading_card_with_sibling_title_and_email(self):
        html = page("""
          <div class="grid">
            <div class="card"><h3><a href="/people/jdoe">Jane A. Doe, MD, PhD</a></h3>
              <p class="title">Associate Dean for Undergraduate Medical Education</p>
              <p><a href="mailto:jane.doe@example.edu">Email</a> | 555-123-4567</p></div>
            <div class="card"><h3>John Roe, MEd</h3>
              <p class="title">Director of Educational Technology</p>
              <p><a href="mailto:jroe@example.edu">jroe@example.edu</a></p></div>
          </div>""")
        res = extract(html)
        ppl = people_by_name(res)
        self.assertEqual(set(ppl), {"Jane A. Doe", "John Roe"})
        jd = ppl["Jane A. Doe"]
        self.assertEqual(jd.credentials, ["MD", "PhD"])
        self.assertEqual(jd.titles[0].priority, 1)
        self.assertEqual(jd.email, "jane.doe@example.edu")
        self.assertEqual(jd.phone, "(555) 123-4567")
        self.assertEqual(jd.profile_url, "https://med.example.edu/people/jdoe")
        jr = ppl["John Roe"]
        self.assertEqual(jr.titles[0].category, "Ed Tech / IT")
        self.assertEqual(jr.email, "jroe@example.edu")

    def test_one_line_name_dash_title(self):
        res = extract(page("""<ul>
            <li>Jane Doe, MD - Associate Dean for Curriculum</li>
            <li>Robert (Bob) Smith, PhD – Assistant Dean for Assessment and Evaluation</li></ul>"""))
        ppl = people_by_name(res)
        self.assertEqual(ppl["Jane Doe"].titles[0].title, "Associate Dean for Curriculum")
        self.assertEqual(ppl["Robert Smith"].titles[0].category, "Curriculum / Assessment / Accreditation")

    def test_one_line_title_colon_name(self):
        res = extract(page("<p>Dean of Students: Maria Garcia</p><p>Vice Dean for Education: Dr. Alan Turing</p>"))
        ppl = people_by_name(res)
        self.assertEqual(ppl["Maria Garcia"].titles[0].category, "Registrar / Scheduling / Student Affairs")
        self.assertEqual(ppl["Alan Turing"].titles[0].priority, 1)

    def test_table_rows(self):
        res = extract(page("""<table><tr><th>Name</th><th>Title</th><th>Email</th></tr>
          <tr><td>Lee, Susan</td><td>Director of Assessment</td><td>slee@example.edu</td></tr>
          <tr><td>Mark Twain, MD</td><td>Senior Associate Dean for Medical Education</td><td>mtwain@example.edu</td></tr>
          </table>"""))
        ppl = people_by_name(res)
        self.assertEqual(ppl["Susan Lee"].email, "slee@example.edu")
        self.assertEqual(ppl["Susan Lee"].titles[0].title, "Director of Assessment")
        self.assertEqual(ppl["Mark Twain"].email, "mtwain@example.edu")
        self.assertEqual(ppl["Mark Twain"].titles[0].priority, 1)

    def test_definition_list_title_first_does_not_cross(self):
        res = extract(page("""<dl>
            <dt>Associate Dean for Curriculum</dt><dd>Ann Lee, MD</dd>
            <dt>Director of Educational Technology</dt><dd>Bo Chen</dd>
            <dt>Dean of Students</dt><dd>Cy Young</dd></dl>"""))
        ppl = people_by_name(res)
        self.assertEqual([t.title for t in ppl["Ann Lee"].titles], ["Associate Dean for Curriculum"])
        self.assertEqual([t.title for t in ppl["Bo Chen"].titles], ["Director of Educational Technology"])
        self.assertEqual([t.title for t in ppl["Cy Young"].titles], ["Dean of Students"])

    def test_flat_headings_name_first_does_not_cross(self):
        res = extract(page("""<div>
            <h2>Associate Deans</h2>
            <h4>Ann Lee</h4><p>Associate Dean for Student Affairs</p><p>alee@example.edu</p>
            <h4>Bo Chen</h4><p>Director of Curriculum</p>
            <h4>Cy Young</h4><p>Professor of Pediatrics</p></div>"""))
        ppl = people_by_name(res)
        self.assertEqual([t.title for t in ppl["Ann Lee"].titles], ["Associate Dean for Student Affairs"])
        self.assertEqual(ppl["Ann Lee"].email, "alee@example.edu")
        self.assertEqual([t.title for t in ppl["Bo Chen"].titles], ["Director of Curriculum"])
        self.assertEqual(ppl["Bo Chen"].email, "")
        self.assertNotIn("Cy Young", ppl)   # no leadership title -> not a contact

    def test_br_separated_people_in_one_paragraph(self):
        res = extract(page("""<p><strong>Ann Lee, MD</strong><br>Associate Dean for Medical Education<br>
            <a href="mailto:ann.lee@example.edu">ann.lee@example.edu</a><br>
            <strong>Bo Chen</strong><br>Director, Learning Technologies<br>(555) 222-3333</p>"""))
        ppl = people_by_name(res)
        self.assertEqual(ppl["Ann Lee"].email, "ann.lee@example.edu")
        self.assertEqual(ppl["Ann Lee"].phone, "")
        self.assertEqual(ppl["Bo Chen"].email, "")
        self.assertEqual(ppl["Bo Chen"].phone, "(555) 222-3333")
        self.assertEqual(ppl["Bo Chen"].titles[0].category, "Ed Tech / IT")

    def test_list_items_with_comma_title(self):
        res = extract(page("""<ul><li><a href="/p/jane">Jane Doe, MD, PhD</a>, Associate Dean for Academic Affairs</li>
            <li>Associate Dean for Student Affairs, Tom Hanks, MD</li></ul>"""))
        ppl = people_by_name(res)
        self.assertEqual(ppl["Jane Doe"].titles[0].priority, 1)
        self.assertEqual(ppl["Jane Doe"].profile_url, "https://med.example.edu/p/jane")
        self.assertEqual(ppl["Tom Hanks"].titles[0].priority, 4)     # title-first comma layout

    def test_title_split_across_lines_is_merged(self):
        res = extract(page("""<div class="person"><div class="name">Ann Lee</div>
            <div>Associate Dean</div><div>Undergraduate Medical Education</div></div>
            <div class="person"><div class="name">Bo Chen</div><div>Director</div></div>"""))
        ppl = people_by_name(res)
        self.assertEqual(ppl["Ann Lee"].titles[0].title, "Associate Dean, Undergraduate Medical Education")
        self.assertEqual(ppl["Ann Lee"].titles[0].priority, 1)

    def test_inline_spans_rendered_as_separate_lines(self):
        res = extract(page("""<div class="c"><a href="/p/1"><span>Ann Lee</span><span>Director of Curriculum</span></a></div>
            <div class="c"><a href="/p/2"><span>Bo Chen</span><span>Dean of Students</span></a></div>"""))
        ppl = people_by_name(res)
        self.assertEqual(ppl["Ann Lee"].titles[0].title, "Director of Curriculum")
        self.assertEqual(ppl["Bo Chen"].titles[0].title, "Dean of Students")

    def test_title_without_name_is_low_confidence_row(self):
        res = extract(page("""<section><h3>Director of Educational Technology</h3><p>Position currently open.</p>
            <p>Contact edtech@example.edu</p></section>"""))
        rows = S.build_rows(res.people, {"name": "X"}, URL, BASE_CFG, "2026-01-01")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "")
        self.assertEqual(rows[0]["confidence"], "low")
        self.assertEqual(rows[0]["office_email"], "edtech@example.edu")
        self.assertEqual(rows[0]["email"], "")


class Classification(unittest.TestCase):
    def setUp(self):
        self.r = S.Rules(BASE_CFG)

    def cat(self, t):
        c = self.r.classify(t)
        return (c.category, c.priority) if c.ok else None

    def test_ume_kept_despite_graduate_medical_substring(self):
        self.assertEqual(self.cat("Associate Dean for Undergraduate Medical Education"), ("UME leadership", 1))
        self.assertEqual(self.cat("Senior Associate Dean for Medical Education (UME and GME)"), ("UME leadership", 1))
        self.assertEqual(self.cat("Vice Dean for Education"), ("UME leadership", 1))

    def test_dropped_roles(self):
        for t in ["Associate Dean for Graduate Medical Education", "Director, Residency Program",
                  "GME Coordinator", "Associate Dean for Research", "Chief Medical Officer, University Hospital",
                  "Director of Development", "Director of Human Resources", "Director of Communications",
                  "Chief Financial Officer", "Dean, School of Nursing", "Fellowship Director",
                  "Associate Dean for Continuing Medical Education", "Division Chief, Cardiology",
                  "Professor of Medical Education"]:
            self.assertIsNone(self.cat(t), t)

    def test_targets_and_general_leadership(self):
        self.assertEqual(self.cat("Assistant Dean for Assessment and Evaluation")[1], 2)
        self.assertEqual(self.cat("LCME Accreditation Coordinator")[1], 2)
        self.assertEqual(self.cat("Director of Educational Technology")[1], 3)
        self.assertEqual(self.cat("Instructional Designer")[1], 3)
        self.assertEqual(self.cat("Chief Information Officer")[1], 3)
        self.assertEqual(self.cat("Registrar")[1], 4)                  # head registrar: kept (owns enrollment)
        self.assertIsNone(self.cat("Associate Registrar"))             # registrar staff: dropped
        self.assertIsNone(self.cat("Director of Financial Aid"))       # financial aid: dropped
        self.assertEqual(self.cat("Associate Dean for Student Affairs")[1], 4)
        self.assertIsNone(self.cat("Director of Admissions & Recruitment"))   # admissions: not a UME-software role
        self.assertEqual(self.cat("Vice Provost"), ("Dean / Provost", 5))
        self.assertEqual(self.cat("Dean"), ("Dean / Provost", 5))
        self.assertIsNone(self.cat("Director of Faculty Development"))
        self.assertIsNone(self.cat("Vice Provost for Faculty Affairs"))      # faculty affairs: dropped

    def test_real_world_junk_titles_rejected(self):
        for t in ["Medical College of Wisconsin Office of the Registrar",
                  "Step 4: Complete & Forward Registrar Confirmation Form",
                  "University Hour: Town Hall & Luncheon with President Carlisle",
                  "Medical School Performance Evaluation (MSPE) (or \u201cDean\u2019s Letter\u201d)",
                  "school.edu/registrar"]:
            self.assertFalse(self.r.is_title(t), t)
        for t in ["Program Director I, Curriculum", "Director, Office of Medical Education"]:
            self.assertTrue(self.r.is_title(t), t)

    def test_department_vice_chair_is_not_ume(self):
        self.assertIsNone(self.cat("Vice Chair, Academic Affairs"))           # department role: dropped
        self.assertEqual(self.cat("Senior Associate Dean for Academic Affairs")[1], 1)

    def test_user_review_drops_faculty_affairs_chairs_and_junior_it(self):
        """From reviewing a real run: faculty affairs/development, department chairs,
        clinical chiefs and junior IT staff are not survey targets."""
        for t in ["Associate Dean of Faculty Affairs", "Associate Dean for Faculty Development",
                  "Senior Vice President and Chief People Officer", "Chair, Department of Psychiatry",
                  "Professor and Chair", "James Robert McCord Professor & Chair, Department of Gynecology & Obstetrics",
                  "Vice Chair of Urology Education", "Chief of Medicine Long Beach VA", "Pediatrician-in-Chief",
                  "Chief Quality Officer, The Emory Clinic", "Clinic Director, APLA Health / Community Instructor",
                  "Network and Systems Administrator I", "IT Consultant II", "IT Manager",
                  "Information Systems/ Business Analyst I"]:
            self.assertIsNone(self.cat(t), t)
        for t, priority in [("Assistant Dean for Information Technology and Chief Information Officer", 3),
                            ("Instructional Technologist/Designer", 3), ("Curriculum Technology Specialist", 3),
                            ("Director of Undergraduate Medical Education", 1)]:
            self.assertEqual(self.cat(t)[1], priority, t)

    def test_user_review_drops_outreach_research_and_executives(self):
        """Second review: community/outreach/humanities, research/core facilities and
        executives who don't run UME or purchasing are dropped; decision-makers stay."""
        for t in ["Director of Community Outreach", "Assistant Dean for Health Humanities",
                  "Associate Dean for Community and Engagement", "Program Director, Clinical Investigation",
                  "Director, Office of Sponsored Programs", "Interim Assistant Dean, Core Facilities",
                  "Interim Assistant Dean, Animal Resources", "Grants Administrator", "President & CEO",
                  "Senior Vice President, General Counsel", "Chief Strategy and Growth Officer",
                  "Vice President, Enterprise Planning and Services", "Dean, Arizona College of Optometry",
                  "Dean, College of Health Sciences, Glendale Campus",
                  "Senior Vice President & Chief Operating Officer",          # dropped in the UME-focus review
                  "MPA Vice President of Administration and Infrastructure"]:
            self.assertIsNone(self.cat(t), t)
        for t, priority in [("Associate Dean for Community Outreach and Medical Education", 1),
                            ("Executive Vice President for Academic Affairs and Provost", 5),
                            ("Vice President for Information Technology Services and Chief Information Officer", 3),
                            ("Senior Vice President & Provost", 5),
                            ("Dean, Emory University School of Medicine", 5),
                            ("Dean, Arizona College of Osteopathic Medicine", 5)]:
            self.assertEqual(self.cat(t)[1], priority, t)

    def test_user_review_3(self):
        """Third review: other degree programs, clinical/research centers, advancement,
        library, HR, police, wellness, financial aid, student-services and admissions/registrar
        staff, analytics, and simulation staff are dropped; their deans/directors and the
        teaching roles stay."""
        for t in ["Physician Assistant Program Director", "Assistant Program Director of Nurse Anesthesia Program",
                  "Director, Master's Program, Health Professional Sciences Concentration",
                  "Director/Pediatric Nephrology", "Chief/Plastic & Reconstructive Surgery",
                  "Director of Viral Vector Core", "Director of the Flow Cytometry and Cell Sorting Facility",
                  "Associate Director of Annual Giving", "Director of Library Services", "HR / Benefits Administrator",
                  "Campus Police Officer", "Assistant Dean for Wellness", "Director of Global Health",
                  "Graduate Student Financial Aid Officer", "Student Loan Repayment Administrator",
                  "Student Services Program Coordinator I", "Campus Administrator", "Associate Registrar",
                  "Admissions Manager", "Senior Admissions and Recruitment Coordinator",
                  "Director, Analytics and Reporting", "Simulation Technologist"]:
            self.assertIsNone(self.cat(t), t)
        self.assertIsNotNone(self.cat("Director of Medical Student Affairs"))

    def test_class_year_after_name(self):
        r = S.Rules(BASE_CFG)
        self.assertEqual(r.parse_name("Annette Grajny, MD '04"), ("Annette Grajny", ["MD"]))
        self.assertEqual(r.parse_oneliner("Annette Grajny, MD '04 | Associate Dean for Simulation Education").title,
                         "Associate Dean for Simulation Education")
        self.assertFalse(r.is_title("LCME finalized Survey Team Report to SOM Dean"))
        self.assertFalse(r.is_title("Registrar\u2019s Office"))

    def test_ume_survey_focus(self):
        """Fourth review, after the UME survey brief: targets are the people who run or buy
        for the UME modules. Clerkship/course faculty, simulation, admissions, admin staff,
        executives and bare titles are dropped; the school's dean and provosts stay at P5."""
        for t, priority in [("Director of Undergraduate Medical Education", 1),
                            ("Campus Dean, MCW-Green Bay", 1),
                            ("Associate Dean, Clinical Education", 2), ("Assistant Dean, Basic Sciences", 2),
                            ("Assistant Dean of Clinical Learning", 2), ("Director, Curriculum Mapping & Integration", 2),
                            ("Faculty Accreditation Lead", 2), ("Assessment Manager", 2),
                            ("Instructional Technologist/Designer", 3), ("Chief Information Officer", 3),
                            ("Registrar", 4), ("Clinical Scheduling Manager", 4), ("Associate Dean for Student Affairs", 4),
                            ("Dean, Emory University School of Medicine", 5), ("Albany Medical College Dean", 5),
                            ("Provost", 5), ("Associate Provost for Curriculum and Experiential Education", 5),
                            ("Executive Vice President for Academic Affairs and Provost", 5)]:
            self.assertEqual(self.cat(t)[1], priority, t)
        for t in ["Family Medicine Clerkship Director", "Psychiatry Clerkship Coordinator",
                  "Education Program Coordinator III (Clerkships)", "Course Director", "Pre-Clerkship Co-Director",
                  "Associate Dean for Simulation Education", "Operational Director, Simulation",
                  "Associate Dean for Admissions and Student Recruitment", "Admissions Director",
                  "Associate Dean, Student Success", "Administrative Coordinator", "Assistant to the Dean",
                  "Chief Operating Officer", "MPA Vice President of Administration and Infrastructure",
                  "Executive Director, Health Affairs", "Director", "Associate Director", "Program Director",
                  "Associate Dean", "Senior Associate Dean", "Technology Specialist",
                  "Associate Dean, Designated Institutional Official", "Associate Dean, Interprofessional Education",
                  "Program Director, AI in Medicine Extracurricular Track", "Past Interim Dean",
                  "Coordinator, Clinic for Counseling and Assessment"]:
            self.assertIsNone(self.cat(t), t)

    def test_best_part_of_a_multi_title_line_counts(self):
        line = ("Associate Dean, Curriculum, School of Medicine; Professor of Medicine, "
                "Vice-Chair for Faculty Development, Department of Medicine")
        self.assertEqual(self.cat(line), ("Curriculum / Assessment / Accreditation", 2))
        self.assertEqual(self.cat("Interim Dean, College of Medicine / Professor of Pediatrics, Chair of Pediatrics")[1], 5)
        self.assertIsNone(self.cat("Chair, Department of Surgery | Vice Chair for Faculty Development"))

    def test_explain_reports_regex(self):
        out = self.r.explain("Associate Dean for Graduate Medical Education")
        self.assertIn("EXCLUDED", out)
        self.assertIn("(?<!under)graduate medical education", out)
        out = self.r.explain("Director of Educational Technology")
        self.assertIn("Ed Tech / IT (priority 3)", out)

    def test_is_title_rejects_headings_and_sentences(self):
        for t in ["Office of the Dean", "Message from the Dean", "Dean's Office", "Associate Deans",
                  "Dr. Doe is the Associate Dean for Curriculum and has served since 2010.", "Leadership"]:
            self.assertFalse(self.r.is_title(t), t)


class Names(unittest.TestCase):
    def setUp(self):
        self.r = S.Rules(BASE_CFG)

    def test_strip_honorifics_and_credentials(self):
        self.assertEqual(self.r.parse_name("Dr. Jane A. Doe, MD, PhD"), ("Jane A. Doe", ["MD", "PhD"]))
        self.assertEqual(self.r.parse_name("John Smith MD MPH"), ("John Smith", ["MD", "MPH"]))
        self.assertEqual(self.r.parse_name("Prof. Ana de la Cruz, M.Ed."), ("Ana de la Cruz", ["M.Ed."]))
        self.assertEqual(self.r.parse_name("Doe, Jane, MHPE"), ("Jane Doe", ["MHPE"]))
        self.assertEqual(self.r.parse_name("Anh Do, DO"), ("Anh Do", ["DO"]))
        self.assertEqual(self.r.parse_name("JANE DOE"), ("Jane Doe", []))

    def test_reject_non_names(self):
        for t in ["Medical Education", "Learn More", "Office of the Dean", "Contact Us", "Student Affairs",
                  "Associate Dean", "Read Bio", "Family Medicine", "UME Curriculum", "Quick Links", "Jane",
                  "Room 204 Smith Hall", "jdoe@example.edu", "Risk Management", "Personal Statement",
                  "Industry Relations", "Achieved Milestones", "No Limits.", "Designated Institutional Official"]:
            self.assertIsNone(self.r.parse_name(t), t)

    def test_real_surnames_survive_word_filters(self):
        for n in ["Patrick Manning", "Lawrence Fleming", "Sarah Van Lone", "Kathy Griendling"]:
            self.assertEqual(self.r.parse_name(n)[0], n)

    def test_residency_pages_are_skipped(self):
        html = page('<div class="c"><h3>Ann Lee</h3><p>Associate Dean for Curriculum</p></div>')
        self.assertEqual(extract(html, url="https://med.example.edu/education/residency/internal-medicine").people, [])
        self.assertEqual(len(extract(html).people), 1)

    def test_names_in_prose_are_ignored(self):
        res = extract(page("""<p>In 2019 <a href="/p/x">Jane Doe</a> was named Associate Dean for Curriculum
           after a national search.</p>"""))
        self.assertEqual(people_by_name(res), {})


class Emails(unittest.TestCase):
    def test_generic_email_goes_to_office_column(self):
        res = extract(page("""<div class="card"><h3>Ann Lee</h3><p>Director of Curriculum</p>
            <p>meded@example.edu</p></div>"""))
        p = people_by_name(res)["Ann Lee"]
        self.assertEqual(p.email, "")
        self.assertEqual(p.office_email, "meded@example.edu")
        self.assertIn("meded@example.edu", res.office_emails)

    def test_outside_email_assigned_only_if_name_matches(self):
        res = extract(page("""<div><div class="card"><h3>Ann Lee</h3><p>Director of Curriculum</p></div>
            <div class="card"><h3>Bo Chen</h3><p>Dean of Students</p></div></div>
            <p>Questions? Write to ann.lee@example.edu or zz9@example.edu</p>"""))
        ppl = people_by_name(res)
        self.assertEqual(ppl["Ann Lee"].email, "ann.lee@example.edu")
        self.assertEqual(ppl["Bo Chen"].email, "")

    def test_neighbor_email_not_taken(self):
        res = extract(page("""<div class="card"><h3>Ann Lee</h3><p>Director of Curriculum</p>
            <p>Assistant: bchen@example.edu</p></div>
            <div class="card"><h3>Bo Chen</h3><p>Curriculum Coordinator</p></div>"""))
        ppl = people_by_name(res)
        self.assertEqual(ppl["Ann Lee"].email, "")

    def test_unmatched_email_in_card_is_kept_but_medium_confidence(self):
        res = extract(page("""<div class="card"><h3>Katelyn Fisher</h3><p>Accreditation Director</p>
            <p>parnells@example.edu</p></div>
            <div class="card"><h3>Ann Lee</h3><p>Director of Curriculum</p><p>alee@example.edu</p></div>"""))
        rows = {r["name"]: r for r in S.build_rows(res.people, {"name": "X"}, URL, BASE_CFG, "d")}
        self.assertEqual(rows["Katelyn Fisher"]["email"], "parnells@example.edu")
        self.assertEqual(rows["Katelyn Fisher"]["email_source"], "listed_unmatched")
        self.assertEqual(rows["Katelyn Fisher"]["confidence"], "medium")
        self.assertEqual((rows["Ann Lee"]["email_source"], rows["Ann Lee"]["confidence"]), ("listed", "high"))

    def test_obfuscated_email(self):
        res = extract(page("""<div class="card"><h3>Ann Lee</h3><p>Director of Assessment</p>
            <p>alee [at] example [dot] edu</p></div>
            <div class="card"><h3>Bo Chen</h3><p>Dean of Students</p><p>bchen at example dot edu</p></div>"""))
        ppl = people_by_name(res)
        self.assertEqual(ppl["Ann Lee"].email, "alee@example.edu")
        self.assertEqual(ppl["Bo Chen"].email, "bchen@example.edu")

    def test_email_name_matching(self):
        self.assertTrue(S.email_matches_name("jdoe", "Jane Doe"))
        self.assertTrue(S.email_matches_name("jane.doe2", "Jane A. Doe"))
        self.assertTrue(S.email_matches_name("doej", "Jane Doe"))
        self.assertTrue(S.email_matches_name("smithj", "Jane Smith-Jones"))
        self.assertFalse(S.email_matches_name("meded", "Jane Doe"))
        self.assertFalse(S.email_matches_name("bchen", "Jane Doe"))

    def test_loose_matching_inside_a_card(self):
        loose = S.email_matches_name_loosely
        self.assertTrue(loose("garrett.helms", "Michael Garrett Helms"))     # middle name as first
        self.assertTrue(loose("roedelst", "Ronald Edelstein"))               # shortened surname
        self.assertTrue(loose("narasimh", "Meera Narasimhan"))
        self.assertTrue(loose("wa10", "Whitney Ayers"))                      # initials + digits
        self.assertTrue(loose("lolaogunyemi", "Omolola Ogunyemi"))           # nickname
        self.assertTrue(loose("lee.day", "Alvin Lee Day"))
        self.assertTrue(loose("kirby.cranford", "Kirby Cranford Lee"))
        for local, name in [("parnells", "Katelyn Fisher"), ("wijones", "Wanette Johnson"),
                            ("rasmuslr", "Laura Linaberry")]:
            self.assertFalse(loose(local, name), local)
        # the strict version (used for emails OUTSIDE the card) stays strict
        self.assertFalse(S.email_matches_name("garrett.helms", "Michael Garrett Helms"))

    def test_department_inboxes_are_generic(self):
        r = S.Rules(BASE_CFG)
        for email in ["medschool@x.edu", "deansofficesomc@x.edu", "pmr@x.edu", "meded@x.edu"]:
            self.assertTrue(r.is_generic_email(email), email)
        for email in ["jdoe@x.edu", "wa10@x.edu", "stephany.smith@x.edu"]:
            self.assertFalse(r.is_generic_email(email), email)

    def test_infer_emails_off_by_default_and_marked_when_on(self):
        html = page("""
          <div class="c"><h3>Ann Lee</h3><p>Director of Curriculum</p><p>ann.lee@example.edu</p></div>
          <div class="c"><h3>Bo Chen</h3><p>Dean of Students</p><p>bo.chen@example.edu</p></div>
          <div class="c"><h3>Cy Young</h3><p>Associate Dean for Medical Education</p></div>""")
        res = extract(html)
        rows = S.build_rows(res.people, {"name": "X"}, URL, BASE_CFG, "d")
        cy = [r for r in rows if r["name"] == "Cy Young"][0]
        self.assertEqual((cy["email"], cy["confidence"]), ("", "medium"))
        rows = S.build_rows(extract(html).people, {"name": "X"}, URL, BASE_CFG, "d", infer=True,
                            families={"example.edu"})
        cy = [r for r in rows if r["name"] == "Cy Young"][0]
        self.assertEqual(cy["email"], "cy.young@example.edu")
        self.assertEqual(cy["email_source"], "inferred")
        self.assertEqual(cy["confidence"], "low")
        ann = [r for r in rows if r["name"] == "Ann Lee"][0]
        self.assertEqual((ann["email_source"], ann["confidence"]), ("listed", "high"))


class RowsAndConfig(unittest.TestCase):
    def test_dedupe_across_pages_and_titles(self):
        a = extract(page('<div class="c"><h3>Dr. Ann B. Lee, MD</h3><p>Associate Dean for Curriculum</p></div>'))
        b = extract(page('<div class="c"><h3>Ann Lee</h3><p>Vice Dean for Education</p><p>alee@example.edu</p></div>'),
                    url="https://med.example.edu/education")
        ppl = a.people + b.people
        rows = S.build_rows(ppl, {"name": "X"}, URL, BASE_CFG, "d")
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["name"], "Ann B. Lee")
        self.assertEqual(r["priority"], 1)
        self.assertEqual(r["title"], "Vice Dean for Education | Associate Dean for Curriculum")
        self.assertEqual(r["email"], "alee@example.edu")
        self.assertEqual(r["confidence"], "high")
        cfg = S.deep_merge(BASE_CFG, {"output": {"row_mode": "person_title"}})
        rows = S.build_rows(ppl, {"name": "X"}, URL, cfg, "d")
        self.assertEqual(len(rows), 2)

    def test_config_override_changes_result(self):
        html = page('<div class="c"><h3>Ann Lee</h3><p>Vice Dean for Research</p></div>')
        self.assertEqual(people_by_name(extract(html)), {})
        cfg = copy.deepcopy(BASE_CFG)
        cfg["exclude_regex"] = [p for p in cfg["exclude_regex"] if "research" not in p]
        S.validate_config(cfg)
        p = people_by_name(extract(html, cfg))["Ann Lee"]
        self.assertEqual(p.titles[0].category, "Dean / Provost")
        # priorities filter (as in the ume_only profile)
        cfg2 = S.load_config(profile="ume_only")
        res = extract(page('<div class="c"><h3>Ann Lee</h3><p>Dean of Students</p></div>'
                           '<div class="c"><h3>Bo Chen</h3><p>Associate Dean for UME</p></div>'), cfg2)
        rows = S.build_rows(res.people, {"name": "X"}, URL, cfg2, "d")
        self.assertEqual([r["name"] for r in rows], ["Bo Chen"])

    def test_new_category_via_config(self):
        cfg = copy.deepcopy(BASE_CFG)
        cfg["role_categories"].append({"name": "Learning communities", "priority": 4,
                                       "include_regex": ["learning communit"],
                                       "require_leadership_word": True})
        S.validate_config(cfg)
        r = S.Rules(cfg)
        self.assertEqual(r.classify("Director of Learning Communities").category,
                         "Learning communities")

    def test_validation_errors(self):
        cfg = copy.deepcopy(BASE_CFG)
        cfg["exclude_regex"] = ["(unclosed"]
        cfg["output"]["row_mode"] = "bogus"
        cfg["role_categories"][0]["priority"] = "high"
        with self.assertRaises(S.ConfigError) as cm:
            S.validate_config(cfg)
        msg = str(cm.exception)
        self.assertIn("exclude_regex[0]", msg)
        self.assertIn("row_mode", msg)
        self.assertIn("priority", msg)

    def test_overlay_config_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as fh:
            fh.write("crawl:\n  max_pages: 7\noutput:\n  priorities: [1, 2]\n")
        try:
            cfg = S.load_config(fh.name, profile="quick")
            self.assertEqual(cfg["crawl"]["max_pages"], 20)       # profile beats overlay
            self.assertEqual(cfg["output"]["priorities"], [1, 2])
        finally:
            os.unlink(fh.name)


class Links(unittest.TestCase):
    def test_link_scoring_and_bad_links(self):
        sc = S.LinkScorer(BASE_CFG)
        html = """<a href="/about/leadership">Leadership</a><a href="/news/2024/x">News</a>
                  <a href="/education/ume">Undergraduate Medical Education</a><a href="/apply">Apply</a>
                  <a href="https://www.linkedin.com/school/x">LinkedIn</a><a href="/doc.pdf">PDF</a>"""
        links = {u: s for u, s, _ in sc.links(S.BeautifulSoup(html, "lxml"), "https://med.example.edu/")}
        self.assertIn("https://med.example.edu/about/leadership", links)
        self.assertGreater(links["https://med.example.edu/about/leadership"], 10)
        self.assertIn("https://med.example.edu/education/ume", links)
        self.assertFalse(any("news" in u or "apply" in u or "linkedin" in u or "pdf" in u for u in links))

    def test_gme_links_and_headlines_score_low(self):
        sc = S.LinkScorer(BASE_CFG)
        html = """<a href="/education/medical-education">Office of Medical Education</a>
                  <a href="/education/gme-programs">Graduate Medical Education</a>
                  <a href="/about/story-x">Students connect with leadership on the running trail this fall</a>
                  <a href="/colleges/ccom">Chicago College of Osteopathic Medicine</a>"""
        links = {u.rsplit("/", 1)[1]: s for u, s, _ in
                 sc.links(S.BeautifulSoup(html, "lxml"), "https://x.edu/", ["chicago", "osteopathic"])}
        self.assertGreater(links["medical-education"], 10)
        self.assertLess(links["gme-programs"], 0)            # never followed (below min_link_score)
        self.assertLess(links["story-x"], 5)
        self.assertGreater(links["ccom"], 10)

    def test_domain_family(self):
        self.assertEqual(S.registrable("www.med.umich.edu"), "umich.edu")
        self.assertTrue(S.host_in("medicine.umich.edu", {"umich.edu"}))
        self.assertFalse(S.host_in("umich.edu.evil.com", {"umich.edu"}))


class SchoolSelection(unittest.TestCase):
    def test_filters_and_sampling(self):
        schools = [{"name": f"S{i}", "state": "CA" if i % 2 else "NY", "degree": "MD" if i % 3 else "DO",
                    "url": "", "alt_url": ""} for i in range(20)]
        args = S.parse_args(["--n", "3", "--seed", "3", "--only-state", "CA"])
        a = S.select_schools(schools, args)
        b = S.select_schools(schools, args)
        self.assertEqual([s["name"] for s in a], [s["name"] for s in b])
        self.assertEqual(len(a), 3)
        self.assertTrue(all(s["state"] == "CA" for s in a))

    def test_only_from_report_uses_edited_url(self):
        with tempfile.TemporaryDirectory() as d:
            rp = os.path.join(d, "r.csv")
            with open(rp, "w", newline="", encoding="utf-8") as fh:
                fh.write("name,state,url,status\nAlpha,CA,https://alpha.edu/leadership,no_contacts\nBeta,NY,,ok\n")
            schools = [{"name": "Alpha", "state": "CA", "degree": "MD", "url": "https://alpha.edu", "alt_url": ""},
                       {"name": "Beta", "state": "NY", "degree": "MD", "url": "https://beta.edu", "alt_url": ""}]
            args = S.parse_args(["--only-from", rp, "--status", "no_contacts,partial"])
            sel = S.select_schools(schools, args)
            self.assertEqual([(s["name"], s["url"]) for s in sel], [("Alpha", "https://alpha.edu/leadership")])


class Plumbing(unittest.TestCase):
    def test_login_pages_are_recognized(self):
        from medscraper.fetcher import is_login_url
        for u in ["https://login.emory.edu/idp/profile/SAML2/Redirect/SSO?execution=e2s1",
                  "https://sso.school.edu/", "https://school.edu/Shibboleth.sso/Login",
                  "https://school.edu/cas/login?service=x", "https://school.edu/login"]:
            self.assertTrue(is_login_url(u), u)
        for u in ["https://school.edu/about/leadership", "https://school.edu/authors",
                  "https://med.school.edu/education/index.html"]:
            self.assertFalse(is_login_url(u), u)

    def test_redirect_to_login_page_is_never_followed(self):
        """A local fake website: /staff redirects to a sign-in page. The fetcher must stop
        at the redirect and never request the sign-in page."""
        import http.server
        import threading as th
        requested = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requested.append(self.path)
                if self.path == "/robots.txt":
                    self.send_response(404)
                    self.end_headers()
                elif self.path == "/staff":
                    self.send_response(302)
                    self.send_header("Location", "/idp/profile/SAML2/Redirect/SSO")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.end_headers()
                    self.wfile.write(b"<html><body>ok</body></html>")

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        th.Thread(target=server.serve_forever, daemon=True).start()
        try:
            cfg = S.deep_merge(BASE_CFG, {"crawl": {"delay_seconds": 0}})
            fetcher = S.Fetcher(cfg, "test@example.com")
            fetcher._session().trust_env = False          # talk to the local server directly
            base = f"http://127.0.0.1:{server.server_port}"
            result = fetcher.get(base + "/staff")
            self.assertTrue(result.login_redirect)
            self.assertEqual(result.content, b"")
            self.assertNotIn("/idp/profile/SAML2/Redirect/SSO", requested)
            self.assertEqual(fetcher.get(base + "/about").content, b"<html><body>ok</body></html>")
        finally:
            server.shutdown()
            server.server_close()

    def test_page_queue_pops_highest_score_first_and_ties_in_order(self):
        from medscraper.crawler import PageQueue
        q = PageQueue()
        q.push("a", 5, 1, "link")
        q.push("b", 10, 1, "link")
        q.push("c", 5, 1, "link")
        self.assertEqual([q.pop()[0], q.pop()[0], q.pop()[0]], ["b", "a", "c"])
        self.assertIn("a", q.seen)

    def test_email_username_patterns(self):
        from medscraper.results import make_email_username
        self.assertEqual(make_email_username("flast", "jane", "doe"), "jdoe")
        self.assertEqual(make_email_username("first.last", "jane", "doe"), "jane.doe")
        self.assertEqual(make_email_username("lastf", "jane", "doe"), "doej")

    def test_output_writer_merges_rerun_and_keeps_backup(self):
        from medscraper.output_files import OutputWriter, read_csv
        with tempfile.TemporaryDirectory() as d:
            cols = ["school", "name", "priority"]
            w = OutputWriter(d, cols)
            w.write([{"school": "A", "name": "Ann Lee", "priority": 1}], {"name": "A", "status": "ok"})
            w.write([{"school": "B", "name": "Bo Chen", "priority": 2}], {"name": "B", "status": "partial"})
            w.finalize(make_xlsx=False)
            # re-run school B only: A's rows are kept, B's are replaced
            w = OutputWriter(d, cols, merge_school_names=["B"])
            w.write([{"school": "B", "name": "Cy Young", "priority": 1}], {"name": "B", "status": "ok"})
            contacts, report, _ = w.finalize(make_xlsx=False)
            self.assertEqual([r["name"] for r in contacts], ["Ann Lee", "Cy Young"])
            self.assertEqual([(r["name"], r["status"]) for r in report], [("A", "ok"), ("B", "ok")])
            self.assertTrue(os.path.exists(os.path.join(d, "contacts.bak.csv")))
            self.assertEqual(len(read_csv(os.path.join(d, "contacts.bak.csv"))), 2)

    def test_report_top_contacts_preview(self):
        from medscraper.crawler import _top_contacts
        rows = [{"name": "Bo Chen", "title": "Registrar", "priority": 4, "confidence": "high", "email": "b@x.edu"},
                {"name": "Ann Lee", "title": "Director of UME | Professor", "priority": 1, "confidence": "high",
                 "email": "ann.lee@x.edu"},
                {"name": "", "title": "Director of Assessment", "priority": 2, "confidence": "low", "email": ""}]
        self.assertEqual(_top_contacts(rows),
                         "Ann Lee - Director of UME <ann.lee@x.edu>; Bo Chen - Registrar <b@x.edu>")

    def test_office_emails_limited_to_school_domain_and_relevant_topics(self):
        from medscraper.crawler import CrawlContext, SchoolCrawler
        crawler = SchoolCrawler({"name": "X"}, CrawlContext(config=BASE_CFG, rules=None, extractor=None,
                                                             scorer=None, fetcher=None))
        crawler.families = {"school.edu"}
        self.assertTrue(crawler._useful_office_email("meded@med.school.edu"))
        self.assertTrue(crawler._useful_office_email("registrar@school.edu"))
        for email in ["gme@school.edu", "cme@school.edu", "alumni@school.edu", "lcme@aamc.org",
                      "communications@school.edu", "careerservices@school.edu"]:
            self.assertFalse(crawler._useful_office_email(email), email)

    def test_section_of_a_deep_start_url(self):
        from medscraper.crawler import section_path
        self.assertEqual(section_path("/academics/colleges-schools/medicine/leadership/"),
                         "/academics/colleges-schools/medicine")
        self.assertEqual(section_path("/medicine/index.html"), "/medicine")
        self.assertEqual(section_path("/lerner-college-medicine"), "/lerner-college-medicine")
        for whole_site in ["/", "/en", "/administration/", "/directory/"]:
            self.assertEqual(section_path(whole_site), "", whole_site)

    def test_deep_start_url_probes_and_prefers_its_section(self):
        from medscraper.crawler import CrawlContext, SchoolCrawler
        context = CrawlContext(config=BASE_CFG, rules=None, extractor=None, scorer=S.LinkScorer(BASE_CFG),
                               fetcher=None)
        crawler = SchoolCrawler({"name": "X"}, context)
        crawler._queue_start_pages("https://www.uni.edu/academics/medicine/leadership/")
        self.assertIn("https://www.uni.edu/academics/medicine/about/administration", crawler.queue.seen)
        self.assertNotIn("https://www.uni.edu/academics/medicine/leadership/leadership", crawler.queue.seen)
        self.assertEqual(crawler._link_bonus("https://www.uni.edu/academics/medicine/curriculum"), 5)
        self.assertEqual(crawler._link_bonus("https://www.uni.edu/athletics"), 0)
        # a homepage start URL on the same host means "the whole site": no section preference
        crawler = SchoolCrawler({"name": "Y", "alt_url": "https://med.x.edu/directory/"}, context)
        crawler._queue_start_pages("https://med.x.edu/")
        self.assertEqual(crawler._link_bonus("https://med.x.edu/anything"), 2)

    def test_schools_sharing_a_website_never_run_together(self):
        from medscraper.schools import pick_next_school, school_site_families
        columbia = {"name": "USC Columbia", "url": "https://sc.edu/study/colleges_schools/medicine/"}
        greenville = {"name": "USC Greenville", "url": "https://sc.edu/study/colleges_schools/medicine_greenville/"}
        emory = {"name": "Emory", "url": "https://med.emory.edu/"}
        two_sites = {"name": "UCSF", "url": "https://medschool.ucsf.edu/", "alt_url": "https://meded.ucsf.edu/"}
        no_url = {"name": "Mystery", "url": ""}
        self.assertEqual(school_site_families(two_sites), {"ucsf.edu"})
        waiting = [columbia, greenville, emory, no_url]
        busy = set()
        first = pick_next_school(waiting, busy); busy |= school_site_families(first)
        second = pick_next_school(waiting, busy); busy |= school_site_families(second)
        third = pick_next_school(waiting, busy); busy |= school_site_families(third)
        self.assertEqual([first["name"], second["name"], third["name"]], ["USC Columbia", "Emory", "Mystery"])
        self.assertIsNone(pick_next_school(waiting, busy))           # Greenville must wait for Columbia
        busy -= school_site_families(columbia)
        self.assertEqual(pick_next_school(waiting, busy)["name"], "USC Greenville")

    def test_schools_file_found_from_another_folder(self):
        from medscraper.schools import find_input_file
        here = os.getcwd()
        with tempfile.TemporaryDirectory() as d:
            os.chdir(d)
            try:
                self.assertTrue(os.path.exists(find_input_file("schools.csv")))
            finally:
                os.chdir(here)


if __name__ == "__main__":
    unittest.main(verbosity=2)
