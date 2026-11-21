from django.db import migrations


def label_cohort(apps, schema_editor):
    FormGroup = apps.get_model("applications", "FormGroup")
    group = FormGroup.objects.filter(number=18).first()
    if not group:
        return
    current = "".join(str(group.custom_name or "").lower().split())
    if current in {"", "group18", "grupo18"}:
        group.custom_name = "Corte 1 de 2027"
        group.save(update_fields=["custom_name"])


class Migration(migrations.Migration):
    dependencies = [("applications", "0071_impact_survey_snapshot")]

    operations = [migrations.RunPython(label_cohort, migrations.RunPython.noop)]
