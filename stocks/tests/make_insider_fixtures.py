#!/usr/bin/env python3
"""Write the Form 4 XML fixtures the insider tests parse.

Each file is a standalone, schema-faithful ownership document: the element
names, nesting and <value> wrapping are those of EDGAR's ownership XML
(schemaVersion X0508), so the parser is exercised against the real shape and
not against a convenience format.

PROVENANCE -- read this before trusting a test that depends on an element
name. These documents are SYNTHETIC. They were authored to the published
ownership-XML structure because the SEC was refusing this machine's requests
(Akamai "Request Rate Threshold Exceeded" on both www.sec.gov and
data.sec.gov) at the time they were written, so no real filing could be
saved. Two consequences:

  1. The 10b5-1 element is written here as <aff10b5One>, but the parser does
     NOT look for that name: it matches any element whose tag contains
     "10b5" and records the tag it found on the record as
     `plan_flag_element`. So these fixtures stay valid whatever the real
     element turns out to be, and the real name is reported by the data.
  2. Fixtures taken from real filings should be added beside these, and
     `test_insider_filings.py` will pick up any *.xml in this directory for
     the schema-shape test. Keep the synthetic ones: they cover cases (a
     clean amendment pair, a zero price) that are hard to find on demand.

Run: python make_insider_fixtures.py
"""
from pathlib import Path

OUT = Path(__file__).resolve().parent / "fixtures" / "insider"
OUT.mkdir(parents=True, exist_ok=True)

CIK = "0000320193"
NAME = "Apple Inc."
SYM = "AAPL"


def owner(cik, name, officer=0, director=0, ten=0, title=None):
    t = f"\n            <officerTitle>{title}</officerTitle>" if title else ""
    return f"""    <reportingOwner>
        <reportingOwnerId>
            <rptOwnerCik>{cik}</rptOwnerCik>
            <rptOwnerName>{name}</rptOwnerName>
        </reportingOwnerId>
        <reportingOwnerAddress>
            <rptOwnerStreet1>ONE APPLE PARK WAY</rptOwnerStreet1>
            <rptOwnerCity>CUPERTINO</rptOwnerCity>
            <rptOwnerState>CA</rptOwnerState>
            <rptOwnerZipCode>95014</rptOwnerZipCode>
        </reportingOwnerAddress>
        <reportingOwnerRelationship>
            <isDirector>{director}</isDirector>
            <isOfficer>{officer}</isOfficer>
            <isTenPercentOwner>{ten}</isTenPercentOwner>
            <isOther>0</isOther>{t}
        </reportingOwnerRelationship>
    </reportingOwner>"""


def price_block(price):
    """Three distinct cases: a real price, a footnoted-but-absent price, and
    an explicit zero. The last two must both yield usd=None."""
    if price is None:
        return ("                <transactionPricePerShare>\n"
                "                    <footnoteId id=\"F1\"/>\n"
                "                </transactionPricePerShare>")
    return (f"                <transactionPricePerShare>\n"
            f"                    <value>{price}</value>\n"
            f"                </transactionPricePerShare>")


def nd_tx(code, date, shares, price, ad="A", post=None, plan=None,
          ownership="D", security="Common Stock"):
    plan_el = ""
    if plan is not None:
        plan_el = f"\n                <aff10b5One>{plan}</aff10b5One>"
    post_el = ""
    if post is not None:
        post_el = f"""
            <postTransactionAmounts>
                <sharesOwnedFollowingTransaction>
                    <value>{post}</value>
                </sharesOwnedFollowingTransaction>
            </postTransactionAmounts>"""
    return f"""        <nonDerivativeTransaction>
            <securityTitle><value>{security}</value></securityTitle>
            <transactionDate><value>{date}</value></transactionDate>
            <transactionCoding>
                <transactionFormType>4</transactionFormType>
                <transactionCode>{code}</transactionCode>
                <equitySwapInvolved>0</equitySwapInvolved>{plan_el}
            </transactionCoding>
            <transactionAmounts>
                <transactionShares><value>{shares}</value></transactionShares>
{price_block(price)}
                <transactionAcquiredDisposedCode><value>{ad}</value></transactionAcquiredDisposedCode>
            </transactionAmounts>{post_el}
            <ownershipNature>
                <directOrIndirectOwnership><value>{ownership}</value></directOrIndirectOwnership>
            </ownershipNature>
        </nonDerivativeTransaction>"""


def d_tx(code, date, shares, price, ad="D", plan=None):
    plan_el = ""
    if plan is not None:
        plan_el = f"\n                <aff10b5One>{plan}</aff10b5One>"
    return f"""        <derivativeTransaction>
            <securityTitle><value>Employee Stock Option (right to buy)</value></securityTitle>
            <conversionOrExercisePrice><value>95.00</value></conversionOrExercisePrice>
            <transactionDate><value>{date}</value></transactionDate>
            <transactionCoding>
                <transactionFormType>4</transactionFormType>
                <transactionCode>{code}</transactionCode>
                <equitySwapInvolved>0</equitySwapInvolved>{plan_el}
            </transactionCoding>
            <transactionAmounts>
                <transactionShares><value>{shares}</value></transactionShares>
{price_block(price)}
                <transactionAcquiredDisposedCode><value>{ad}</value></transactionAcquiredDisposedCode>
            </transactionAmounts>
            <underlyingSecurity>
                <underlyingSecurityTitle><value>Common Stock</value></underlyingSecurityTitle>
                <underlyingSecurityShares><value>{shares}</value></underlyingSecurityShares>
            </underlyingSecurity>
            <ownershipNature>
                <directOrIndirectOwnership><value>D</value></directOrIndirectOwnership>
            </ownershipNature>
        </derivativeTransaction>"""


def doc(owners, nd=(), dv=(), doc_type="4", period="2026-11-03"):
    nd_block = ""
    if nd:
        nd_block = "\n    <nonDerivativeTable>\n" + "\n".join(nd) + "\n    </nonDerivativeTable>"
    dv_block = ""
    if dv:
        dv_block = "\n    <derivativeTable>\n" + "\n".join(dv) + "\n    </derivativeTable>"
    return f"""<?xml version="1.0"?>
<ownershipDocument>
    <schemaVersion>X0508</schemaVersion>
    <documentType>{doc_type}</documentType>
    <periodOfReport>{period}</periodOfReport>
    <notSubjectToSection16>0</notSubjectToSection16>
    <issuer>
        <issuerCik>{CIK}</issuerCik>
        <issuerName>{NAME}</issuerName>
        <issuerTradingSymbol>{SYM}</issuerTradingSymbol>
    </issuer>
{owners}{nd_block}{dv_block}
    <footnotes>
        <footnote id="F1">Price not reported on this line.</footnote>
    </footnotes>
    <ownerSignature>
        <signatureName>/s/ Attorney in Fact</signatureName>
        <signatureDate>{period}</signatureDate>
    </ownerSignature>
</ownershipDocument>
"""


CEO = owner("0001214128", "COOK TIMOTHY D", officer=1, title="Chief Executive Officer")
CFO = owner("0001051401", "PAREKH KEVAN", officer=1, title="Chief Financial Officer")
VP = owner("0001496686", "ADAMS KATHERINE L", officer=1,
           title="Senior Vice President, General Counsel")
DIR1 = owner("0001234501", "JUNG ANDREA", director=1)
DIR2 = owner("0001234502", "GORE ALBERT JR", director=1)
DIR3 = owner("0001234503", "SUGAR RONALD D", director=1)
TEN = owner("0001234504", "BIG FUND LP", ten=1)

FILES = {
    # 1. open-market purchase, CEO, post-2023, checkbox present and unticked
    "buy_open_market.xml": doc(CEO, nd=[
        nd_tx("P", "2026-11-03", 1000, "225.50", ad="A", post=101000, plan=0)]),

    # 2. open-market sale, CFO, checkbox unticked -> discretionary
    "sell_discretionary.xml": doc(CFO, nd=[
        nd_tx("S", "2026-10-20", 4000, "230.00", ad="D", post=56000, plan=0)]),

    # 3. sale under a 10b5-1 plan -> planned, not discretionary
    "sell_planned_10b51.xml": doc(VP, nd=[
        nd_tx("S", "2026-10-15", 9000, "228.75", ad="D", post=71000, plan=1)]),

    # 4. pre-2023 sale: no checkbox existed, so plan status is unknown
    "sell_pre2023.xml": doc(CFO, nd=[
        nd_tx("S", "2022-08-10", 5000, "170.00", ad="D", post=40000)],
        period="2022-08-10"),

    # 5. award: code A, excluded
    "award.xml": doc(CEO, nd=[
        nd_tx("A", "2026-10-01", 250000, "0", ad="A", post=350000, plan=0)]),

    # 6. tax withholding: code F, excluded
    "tax_withholding.xml": doc(CEO, nd=[
        nd_tx("F", "2026-10-01", 120000, "224.00", ad="D", post=230000, plan=0)]),

    # 7. gift: code G, excluded
    "gift.xml": doc(DIR1, nd=[
        nd_tx("G", "2026-09-15", 2000, None, ad="D", post=18000, plan=0)]),

    # 8. disposition to the issuer: code D, excluded
    "disposition_to_issuer.xml": doc(DIR2, nd=[
        nd_tx("D", "2026-09-10", 800, "221.00", ad="D", post=9200, plan=0)]),

    # 9. cashless exercise: derivative M, non-derivative M acquiring shares,
    #    and a same-day S disposing of them. The S must land in
    #    exercise-related, never in discretionary.
    "exercise_and_sale.xml": doc(VP,
        nd=[nd_tx("M", "2026-09-05", 30000, "95.00", ad="A", post=101000, plan=0),
            nd_tx("S", "2026-09-05", 30000, "229.40", ad="D", post=71000, plan=0)],
        dv=[d_tx("M", "2026-09-05", 30000, "0")],
        period="2026-09-05"),

    # 10. derivative-table purchase. Code P on the DERIVATIVE table is not an
    #     open-market purchase of stock and must never be counted as one.
    "derivative_only_buy.xml": doc(TEN,
        dv=[d_tx("P", "2026-08-20", 15000, "12.50", ad="A")],
        period="2026-08-20"),

    # 11. multi-owner filing: two reporting owners, ONE transaction. The
    #     transaction counts once; the owners count as two insiders.
    "multi_owner.xml": doc(DIR1 + "\n" + DIR2, nd=[
        nd_tx("P", "2026-08-11", 1500, "210.00", ad="A", post=21500, plan=0)],
        period="2026-08-11"),

    # 12. the original of an amended pair: wrong share count
    "amend_original.xml": doc(DIR3, nd=[
        nd_tx("P", "2026-07-07", 9999, "205.00", ad="A", post=29999, plan=0)],
        period="2026-07-07"),

    # 13. the amendment: same issuer, owner and period; corrected to 500
    "amend_amendment.xml": doc(DIR3, nd=[
        nd_tx("P", "2026-07-07", 500, "205.00", ad="A", post=20500, plan=0)],
        doc_type="4/A", period="2026-07-07"),

    # 14. purchase with no price on the filing -> usd must be None
    "buy_no_price.xml": doc(DIR1, nd=[
        nd_tx("P", "2026-06-02", 700, None, ad="A", post=18700, plan=0)],
        period="2026-06-02"),

    # 15. purchase with an explicit zero price -> usd must be None, never 0.0
    "buy_zero_price.xml": doc(DIR2, nd=[
        nd_tx("P", "2026-06-03", 600, "0", ad="A", post=9800, plan=0)],
        period="2026-06-03"),

    # 16. a $2,000 director purchase: listed, but under the verdict threshold
    "buy_small_director.xml": doc(DIR3, nd=[
        nd_tx("P", "2026-05-20", 10, "200.00", ad="A", post=20010, plan=0)],
        period="2026-05-20"),

    # 17. indirect ownership, by a trust
    "buy_indirect.xml": doc(DIR1, nd=[
        nd_tx("P", "2026-05-12", 2000, "199.00", ad="A", post=12000, plan=0,
              ownership="I")],
        period="2026-05-12"),

    # 18. malformed: truncated XML, to prove one bad filing cannot raise
    "broken_truncated.xml": "<?xml version=\"1.0\"?>\n<ownershipDocument>\n  <documentType>4</document",
}

for name, body in FILES.items():
    (OUT / name).write_text(body, "utf-8")
    print(f"wrote {name} ({len(body)}b)")
print(f"{len(FILES)} fixtures in {OUT}")
