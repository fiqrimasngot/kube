"""Apply with `kubectl -n security exec -i deploy/authentik-server -- ak shell < scripts/configure-mealie-email.py`.
Run after creating the Mealie OAuth provider. Does not change its authorization flow or other providers.
"""
from django.db import transaction
from authentik.core.models import Application
from authentik.flows.models import Flow, FlowStageBinding
from authentik.policies.models import PolicyBinding
from authentik.policies.expression.models import ExpressionPolicy
from authentik.providers.oauth2.models import ScopeMapping
from authentik.stages.identification.models import IdentificationStage
from authentik.stages.email.models import EmailStage
from authentik.stages.redirect.models import RedirectStage

slug = 'mealie-verify-email'
# No login stage: this flow can attest an address, not establish a login session.
own = '''u = request.context.get("pending_user")
h = request.http_request.user
return bool(h.is_authenticated and u and h.pk == u.pk and u.is_active and u.email and not request.context.get("email"))'''
record = '''from django.core.signing import Signer
from django.db import transaction
from authentik.core.models import User
t = request.context.get("is_restored")
u = request.context.get("pending_user")
h = request.http_request.user
if not (t and u and h.is_authenticated and h.pk == u.pk == t.user_id and t.flow.slug == "mealie-verify-email" and t.identifier.startswith("ak-email-stage-mealie-mailbox-proof-")):
    return False
# Inspect the original emailed plan, not session context merged at redemption.
ctx = t.plan.context
original = ctx.get("pending_user")
if not original or original.pk != h.pk or ctx.get("email") or not original.email:
    return False
with transaction.atomic():
    user = User.objects.select_for_update().get(pk=h.pk)
    if not user.is_active or user.email != original.email:
        return False
    user.attributes["mealie_mailbox_receipt"] = Signer(salt="mealie-mailbox-v1").signature(str(user.pk) + ":" + user.email)
    user.save(update_fields=["attributes"])
return True'''
claim = '''from django.core.signing import Signer
from secrets import compare_digest
u = request.user
receipt = u.attributes.get("mealie_mailbox_receipt", "")
expected = Signer(salt="mealie-mailbox-v1").signature(str(u.pk) + ":" + u.email)
return {"email": u.email, "email_verified": bool(u.email and isinstance(receipt, str) and receipt.isascii() and compare_digest(receipt, expected))}'''
with transaction.atomic():
    app = Application.objects.get(slug='mealie')
    provider = app.provider.oauth2provider
    assert Application.objects.filter(provider=provider).count() == 1
    default = ScopeMapping.objects.get(managed='goauthentik.io/providers/oauth2/scope-email')
    mapping, _ = ScopeMapping.objects.update_or_create(name='Mealie verified mailbox', defaults={'scope_name':'email','expression':claim})
    existing = set(ScopeMapping.objects.filter(provider=provider, scope_name='email').values_list('pk',flat=True))
    assert existing in ({default.pk}, {mapping.pk}), 'Unexpected existing email mapping; refusing to replace it.'
    flow, _ = Flow.objects.update_or_create(slug=slug, defaults={'name':'Mealie mailbox verification','title':'Verify your email for Mealie','designation':'stage_configuration','authentication':'require_authenticated'})
    identify, _ = IdentificationStage.objects.update_or_create(name='Mealie identify mailbox owner', defaults={'user_fields':['username','email'],'show_matched_user':False,'pretend_user_exists':True})
    mail, _ = EmailStage.objects.update_or_create(name='Mealie mailbox proof', defaults={'activate_user_on_success':False,'use_global_settings':True,'template':'email/account_confirmation.html','subject':'Verify your email for Mealie','token_expiry':'minutes=15'})
    done, _ = RedirectStage.objects.update_or_create(name='Mealie verification complete', defaults={'mode':'static','keep_context':False,'target_static':'https://recipes.fiqriha.kim/'})
    for index, stage, expr in [(10, identify, None),(20, mail, own),(30, done, record)]:
        binding, _ = FlowStageBinding.objects.update_or_create(target=flow, stage=stage, order=index, defaults={'evaluate_on_plan':False,'re_evaluate_policies':True})
        if expr:
            policy, _ = ExpressionPolicy.objects.update_or_create(name='Mealie: '+stage.name,defaults={'expression':expr})
            PolicyBinding.objects.update_or_create(target=binding,policy=policy,order=0,defaults={'enabled':True,'failure_result':False,'negate':False})
    assert FlowStageBinding.objects.filter(target=flow).count()==3
    provider.property_mappings.remove(default)
    provider.property_mappings.add(mapping)
print('Configured Mealie mailbox verification.')
