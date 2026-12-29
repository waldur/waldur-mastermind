from django.db import migrations

# The currency codes openportal knows. It spelt them in lower case up to 0.94
# and in upper case from 0.95 on. Listed here rather than asked of the library,
# so that the migration does the same thing whatever version runs it.
CURRENCIES = """
    AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND
    BOB BOV BRL BSD BTN BWP BYN BZD CAD CDF CHE CHF CHW CLF CLP CNY COP COU
    CRC CUC CUP CVE CZK DJF DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS
    GIP GMD GNF GTQ GYD HKD HNL HTG HUF IDR ILS INR IQD IRR ISK JMD JOD JPY
    KES KGS KHR KMF KPW KRW KWD KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA
    MKD MMK MNT MOP MRU MUR MVR MWK MXN MXV MYR MZN NAD NGN NIO NOK NPR NZD
    OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD RUB RWF SAR SBD SCR SDG SEK
    SGD SHP SLE SLL SOS SRD SSP STN SVC SYP SZL THB TJS TMT TND TOP TRY TTD
    TWD TZS UAH UGX USD USN UYI UYU UYW UZS VED VES VND VUV WST XAF XAG XAU
    XBA XBB XBC XBD XCD XCG XDR XOF XPD XPF XPT XSU XUA YER ZAR ZMW ZWG ZWL
""".split()

NEW_SPELLING = {code.lower(): code for code in CURRENCIES} | {
    "\u00a3": "GBP",
    "\u20ac": "EUR",
    "mbhr": "MBHR",
}
# The symbols are not restored: "gbp" and "GBP" both named the same rate.
OLD_SPELLING = {new: old for old, new in NEW_SPELLING.items() if old == new.lower()}


def respell(mapping, spelling):
    """
    mapping with its keys respelt. A respelt key is the one awards matched
    until now, so its rate wins over a key that already had the new spelling.
    """
    kept = {units: rate for units, rate in mapping.items() if units not in spelling}
    # Codes after symbols: a template with both keeps the rate of the code.
    respelt = {
        spelling[units]: mapping[units]
        for units in sorted(mapping, key=str.isalpha)
        if units in spelling
    }
    return kept | respelt


def _respell_templates(apps, spelling):
    ProjectTemplate = apps.get_model("waldur_openportal", "ProjectTemplate")
    for template in ProjectTemplate.objects.all():
        mapping = respell(template.allocation_units_mapping or {}, spelling)
        if mapping != (template.allocation_units_mapping or {}):
            template.allocation_units_mapping = mapping
            template.save(update_fields=["allocation_units_mapping"])


def forwards(apps, schema_editor):
    _respell_templates(apps, NEW_SPELLING)


def backwards(apps, schema_editor):
    _respell_templates(apps, OLD_SPELLING)


class Migration(migrations.Migration):
    dependencies = [
        ("waldur_openportal", "0044_managedproject_allocation_review"),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
