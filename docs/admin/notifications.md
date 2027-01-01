# Notifications

When a notification is removed from a release, its database row is not deleted automatically. Run `waldur load_notifications <file> --prune` to report and remove notifications whose key is no longer listed below, along with any of their templates that no other notification declares and that have no operator-customised content. Customised template content is never deleted automatically.

## Enabling notifications

A notification that a release adds is registered disabled, unless the release says otherwise, and a disabled notification sends no email. After an upgrade, check this list for new notifications and enable the ones you need. Either list them with the value `true` in the file passed to `waldur load_notifications <file>` (in waldur-helm, `waldur.notifications` in `values.yaml`), or have a staff user enable them in the notifications list of the administration interface (the `enable` action of `/api/notification-messages/`). Keys not listed in the file keep their current state.

The call-management reviewer workflow depends on these notifications, which are disabled until enabled:

- `proposal.reviewer_assignment_invitation` — the email a reviewer receives when an assignment batch is sent to them
- `proposal.assignment_expiry_reminder` — the reminder before an assignment batch expires
- `proposal.assignment_batch_expired` — tells call managers that a batch expired without a full response
- `proposal.reviewer_pool_invitation_expired` — tells the inviting call manager that a reviewer pool invitation expired

## WALDUR_CORE.STRUCTURE

### structure.change_email_request

A notification sent out when an email change is requested. Recipient is the old email address.

#### Templates

=== "structure/change_email_request_subject.txt"

```txt

    Verify new email address.

```

=== "structure/change_email_request_message.txt"

```txt

    To confirm the change of email address from {{ request.user.email }} to {{ request.email }}, follow the {{ link }}.

```

=== "structure/change_email_request_message.html"

```txt

    <p>To confirm the change of email address from {{ request.user.email }} to {{ request.email }}, follow the <a href="{{ link }}">link</a>.</p>

```

### structure.membership_review_due

Sent to the reviewers of a project when its quarterly membership review is due, if the organization has review emails on.

#### Templates

=== "structure/membership_review_due_subject.txt"

```txt

    Membership review due for {{ project.name }}

```

=== "structure/membership_review_due_message.txt"

```txt

    Hello!

    It is time to review who belongs to project {{ project.name }}. Please confirm who still needs access and remove those who have left:
    {{ review_url }}

    Thank you!

```

=== "structure/membership_review_due_message.html"

```txt

    <p>Hello!</p>
    <p>It is time to review who belongs to project <strong>{{ project.name }}</strong>.</p>
    <p>Please <a href="{{ review_url }}">confirm who still needs access and remove those who have left</a>.</p>
    <p>Thank you!</p>

```

### structure.membership_review_overdue

Sent once a membership review is a month overdue, to its reviewers and the people in the organization who may remove members, if the organization has review emails on.

#### Templates

=== "structure/membership_review_overdue_subject.txt"

```txt

    Membership review overdue for {{ project.name }}

```

=== "structure/membership_review_overdue_message.txt"

```txt

    Hello!

    The membership review of project {{ project.name }} has been waiting for over a month. Please confirm who still needs access and remove those who have left:
    {{ review_url }}

    Thank you!

```

=== "structure/membership_review_overdue_message.html"

```txt

    <p>Hello!</p>
    <p>The membership review of project <strong>{{ project.name }}</strong> has been waiting for over a month.</p>
    <p>Please <a href="{{ review_url }}">confirm who still needs access and remove those who have left</a>.</p>
    <p>Thank you!</p>

```

### structure.notification_project_end_date_change_request_approved

Notifies the requester when their project end date change request is approved.

#### Templates

=== "structure/notification_project_end_date_change_request_approved_subject.txt"

```txt

    Project end date change request for {{ project_end_date_change_request.project.name }} has been approved

```

=== "structure/notification_project_end_date_change_request_approved_message.txt"

```txt

    Hello!

    Your request to change the end date of project {{ project_end_date_change_request.project.name }} to {{ project_end_date_change_request.requested_end_date }} has been approved.

    You can view the project here:
    {{ project_url }}

    Thank you!

```

=== "structure/notification_project_end_date_change_request_approved_message.html"

```txt

    <p>Hello!</p>
    <p>Your request to change the end date of project <strong>{{ project_end_date_change_request.project.name }}</strong> to <strong>{{ project_end_date_change_request.requested_end_date }}</strong> has been approved.</p>
    <p>You can <a href="{{ project_url }}">view the project here</a>.</p>
    <p>Thank you!</p>

```

### structure.notification_project_end_date_change_request_created

Notifies organization owners when a project member requests to change project end date.

#### Templates

=== "structure/notification_project_end_date_change_request_created_subject.txt"

```txt

    Project end date change request for {{ project_end_date_change_request.project.name }}

```

=== "structure/notification_project_end_date_change_request_created_message.txt"

```txt

    Hello!

    {{ project_end_date_change_request.created_by.full_name }} has requested to change the end date of project {{ project_end_date_change_request.project.name }} from {{ project_end_date_change_request.project.end_date }} to {{ project_end_date_change_request.requested_end_date }}.

    Please review and approve or reject the request:
    {{ project_url }}

    Thank you!

```

=== "structure/notification_project_end_date_change_request_created_message.html"

```txt

    <p>Hello!</p>
    <p>{{ project_end_date_change_request.created_by.full_name }} has requested to change the end date of project <strong>{{ project_end_date_change_request.project.name }}</strong> to <strong>{{ project_end_date_change_request.requested_end_date }}</strong>.</p>
    <p>Please <a href="{{ project_url }}">review and approve or reject the request</a>.</p>
    <p>Thank you!</p>

```

### structure.notification_project_end_date_change_request_rejected

Notifies the requester when their project end date change request is rejected.

#### Templates

=== "structure/notification_project_end_date_change_request_rejected_subject.txt"

```txt

    Project end date change request for {{ project_end_date_change_request.project.name }} has been rejected

```

=== "structure/notification_project_end_date_change_request_rejected_message.txt"

```txt

    Hello!

    Your request to change the end date of project {{ project_end_date_change_request.project.name }} to {{ project_end_date_change_request.requested_end_date }} has been rejected.

    You can view the project here:
    {{ project_url }}

    Thank you!

```

=== "structure/notification_project_end_date_change_request_rejected_message.html"

```txt

    <p>Hello!</p>
    <p>Your request to change the end date of project <strong>{{ project_end_date_change_request.project.name }}</strong> to <strong>{{ project_end_date_change_request.requested_end_date }}</strong> has been rejected.</p>
    <p>You can <a href="{{ project_url }}">view the project here</a>.</p>
    <p>Thank you!</p>

```

### structure.notifications_profile_changes_operator

A notification sent to Waldur operators when a user's profile is updated.

#### Templates

=== "structure/notifications_profile_changes_operator_subject.txt"

```txt

    Owner details have been updated

```

=== "structure/notifications_profile_changes_operator_message.txt"

```txt

    Owner of
    {% for o in organizations %}
        {{ o.name }} {% if o.abbreviation %} ({{ o.abbreviation }}){% endif %}{% if not forloop.last %}, {% endif %}
    {% endfor %}

    {{user.full_name}} (id={{ user.id }}) has changed

    {% for f in fields %}
        {{ f.name }} from {{ f.old_value }} to {{ f.new_value }}{% if not forloop.last %}, {% else %}.{% endif %}
    {% endfor %}

```

=== "structure/notifications_profile_changes_operator_message.html"

```txt

    Owner of
    {% for o in organizations %}
        {{ o.name }} {% if o.abbreviation %} ({{ o.abbreviation }}){% endif %}{% if not forloop.last %}, {% endif %}
    {% endfor %}

    {{user.full_name}} (id={{ user.id }}) has changed

    {% for f in fields %}
        {{ f.name }} from {{ f.old_value }} to {{ f.new_value }}{% if not forloop.last %}, {% else %}.{% endif %}
    {% endfor %}

```

### structure.operator_report

Weekly summary of the previous 7 days, sent to OPERATOR_REPORT_EMAILS on OPERATOR_REPORT_DAY_OF_WEEK. The purchase orders section attaches purchase order documents.

#### Templates

=== "structure/operator_report_subject.txt"

```txt

    {% load i18n %}{% blocktrans %}Operator report {{ period_label }}{% endblocktrans %}

```

=== "structure/operator_report_message.txt"

```txt

    {% load i18n %}{% trans "Operator report" %}
    {% trans "Period" %}: {{ period_label }}
    {% for section in sections %}
    {{ section.title }}
    {{ section.text }}
    {% endfor %}
    {% trans "This is an automated weekly report." %}

```

=== "structure/operator_report_message.html"

```txt

    {% load i18n %}
    <!DOCTYPE html>
    <html>
    <body style="font-family: Arial, sans-serif; max-width: 800px; margin: 0 auto; padding: 20px;">
      <h1 style="color: #333;">{% trans "Operator report" %}</h1>
      <p style="color: #666;">{% trans "Period" %}: {{ period_label }}</p>
      {% for section in sections %}
        <h2 style="color: #444; border-bottom: 1px solid #ddd; padding-bottom: 8px;">{{ section.title }}</h2>
        {{ section.html|safe }}
      {% endfor %}
      <p style="color: #999; font-size: 12px;">{% trans "This is an automated weekly report." %}</p>
    </body>
    </html>

```

### structure.project_digest

Periodic project summary digest sent to project members.

#### Templates

=== "structure/project_digest_subject.txt"

```txt

    {% load i18n %}{% blocktrans with org=organization_name %}Project Summary - {{ org }}{% endblocktrans %}

```

=== "structure/project_digest_message.txt"

```txt

    {% load i18n %}{% trans "Project Summary" %} - {{ organization_name }}
    {% trans "Period" %}: {{ period_label }}

    {% for project in projects %}
    {{ project.name }}
    {% for section in project.sections %}
    {{ section.title }}
    {{ section.text_content }}
    {% endfor %}
    ---
    {% endfor %}

    {% blocktrans with org=organization_name %}This is an automated digest from {{ org }}.{% endblocktrans %}

```

=== "structure/project_digest_message.html"

```txt

    {% load i18n %}
    <!DOCTYPE html>
    <html>
    <body style="font-family: Arial, sans-serif; max-width: 800px; margin: 0 auto; padding: 20px;">
      <h1 style="color: #333;">{% trans "Project Summary" %} - {{ organization_name }}</h1>
      <p style="color: #666;">{% trans "Period" %}: {{ period_label }}</p>

      {% for project in projects %}
        <h2 style="color: #444; border-bottom: 1px solid #ddd; padding-bottom: 8px;">{{ project.name }}</h2>
        {% for section in project.sections %}
          <h3 style="color: #555;">{{ section.title }}</h3>
          {{ section.html_content|safe }}
        {% endfor %}
        <hr style="border: none; border-top: 1px solid #eee; margin: 20px 0;">
      {% endfor %}

      <p style="color: #999; font-size: 12px;">
        {% blocktrans with org=organization_name %}This is an automated digest from {{ org }}.{% endblocktrans %}
      </p>
    </body>
    </html>

```

### structure.structure_role_granted

A notification sent out when a role is granted. The recipient is the user who received the role.

#### Templates

=== "structure/structure_role_granted_subject.txt"

```txt

    Role granted.

```

=== "structure/structure_role_granted_message.txt"

```txt

    Role {{ permission.role }}  for {{ structure }} has been granted.

```

=== "structure/structure_role_granted_message.html"

```txt

    <p>Role {{ permission.role }}  for {{ structure }} has been granted.</p>

```

## WALDUR_CORE.USERS

### users.call_invitation_created

Sent to a user invited to a call for proposals so they can accept the invitation.

#### Templates

=== "users/call_invitation_created_subject.txt"

```txt

    {% if reminder %}
    REMINDER: Invitation to the call "{{ name }}"
    {% else %}
    Invitation to the call "{{ name }}"
    {% endif %}

```

=== "users/call_invitation_created_message.txt"

```txt

    Hello!

    {{ sender }} has invited you to take part in the call for proposals "{{ name }}"{% if organizer_name %} organised by {{ organizer_name }}{% endif %} as {{ role }}.

    Please visit the link below to sign up and accept your invitation:
    {{ link }}

    Please note: this invitation expires at {{ invitation.get_expiration_time|date:'d.m.Y H:i' }}!
    {% if scope_link %}
    Once you have accepted it, the call is available at:
    {{ scope_link }}
    {% endif %}
    {{ extra_invitation_text }}

```

=== "users/call_invitation_created_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Invitation to the call "{{ name }}"</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        {{ sender }} has invited you to take part in the call for proposals
        "<strong>{{ name }}</strong>"{% if organizer_name %} organised by {{ organizer_name }}{% endif %}
        as {{ role }}.<br>
        Please visit <a href="{{ link }}">this page</a> to sign up and accept your invitation.
        Please note: this invitation expires at {{ invitation.get_expiration_time|date:'d.m.Y H:i' }}!
    </p>
    {% if scope_link %}
    <p>
        Once you have accepted it, the call is available <a href="{{ scope_link }}">here</a>.
    </p>
    {% endif %}
    <p>
        {{ extra_invitation_text }}
    </p>
    </body>
    </html>

```

### users.invitation_approved

Sent to a new user after their invitation is approved and a new account is created for them.

#### Templates

=== "users/invitation_approved_subject.txt"

```txt

    Account has been created

```

=== "users/invitation_approved_message.txt"

```txt

    Hello!

    {{ sender }} has invited you to join {{ name }} {{ type }} in {{ role }} role.
    {% if project_start_date %}
    The project starts on {{ project_start_date|date:'j F Y' }}. You can accept this invitation before then. Resources become available on the start date.
    {% endif %}
    Please visit the link below to sign up and accept your invitation:
    {{ link }}

    Your credentials are as following.

    Username is {{ username }}

    Your password is {{ password }}

```

=== "users/invitation_approved_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Account has been created</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        {{ sender }} has invited you to join {{ name }} {{ type }} in {{ role }} role.<br>
        {% if project_start_date %}
        The project starts on {{ project_start_date|date:'j F Y' }}. You can accept this invitation before then. Resources become available on the start date.<br>
        {% endif %}
        Please visit <a href="{{ link }}">this page</a> to sign up and accept your invitation.
    </p>
    <p>
      Your credentials are as following.
    </p>
    <p>
      Your username is {{ username }}
    </p>
    <p>
      Your password is {{ password }}
    </p>
    </body>
    </html>

```

### users.invitation_created

Sent to an invited user so they can accept the invitation.

#### Templates

=== "users/invitation_created_subject.txt"

```txt

    {% if reminder %}
    REMINDER: Invitation to {{ name }} {{ type }}
    {% else %}
    Invitation to {{ name }} {{ type }}
    {% endif %}

```

=== "users/invitation_created_message.txt"

```txt

    Hello!

    {{ sender }} has invited you to join {{ name }} {{ type }} in {{ role }} role.
    {% if project_start_date %}
    The project starts on {{ project_start_date|date:'j F Y' }}. You can accept this invitation before then. Resources become available on the start date.
    {% endif %}
    Please visit the link below to sign up and accept your invitation:
    {{ link }}
    {{ extra_invitation_text }}

```

=== "users/invitation_created_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Invitation to {{ name }} {{ type }}</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        {{ sender }} has invited you to join {{ name }} {{ type }} in {{ role }} role.<br>
        {% if project_start_date %}
        The project starts on {{ project_start_date|date:'j F Y' }}. You can accept this invitation before then. Resources become available on the start date.<br>
        {% endif %}
        Please visit <a href="{{ link }}">this page</a> to sign up and accept your invitation.
        Please note: this invitation expires at {{ invitation.get_expiration_time|date:'d.m.Y H:i' }}!
    </p>
    <p>
        {{ extra_invitation_text }}
    </p>
    </body>
    </html>

```

### users.invitation_expired

Sent to the invitation creator to inform them that an invitation has expired.

#### Templates

=== "users/invitation_expired_subject.txt"

```txt

    Invitation has expired

```

=== "users/invitation_expired_message.txt"

```txt

    Hello!

    An invitation to {{ invitation.email }} has expired.
    This invitation expires at {{ invitation.get_expiration_time|date:'d.m.Y H:i' }}.

```

=== "users/invitation_expired_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Invitation to {{ invitation.email }} has expired</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        An invitation to {{ invitation.email }} has expired <br>
        An invitation to {{ invitation.email }} has expired at {{ invitation.get_expiration_time|date:'d.m.Y H:i' }}.

    </p>
    </body>
    </html>

```

### users.invitation_rejected

Sent to the invitation creator to inform them that their invitation has been rejected.

#### Templates

=== "users/invitation_rejected_subject.txt"

```txt

    Invitation has been rejected

```

=== "users/invitation_rejected_message.txt"

```txt

    Hello!

    The following invitation has been rejected.

    Full name: {{ invitation.full_name }}

    Target: {{ name }} {{ type }}

    Role: {{ role }}

```

=== "users/invitation_rejected_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Invitation to {{ name }} {{ type }}</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
      The following invitation has been rejected.
    </p>

    <p>
      Full name: {{ invitation.full_name }}
    </p>

    <p>
      Target: {{ name }} {{ type }}
    </p>

    <p>
      Role: {{ role }}
    </p>
    </body>
    </html>

```

### users.invitation_requested

Sent to staff users so they can approve or reject a pending invitation.

#### Templates

=== "users/invitation_requested_subject.txt"

```txt

    Invitation request

```

=== "users/invitation_requested_message.txt"

```txt

    Hello!

    {{ sender }} has created invitation request for the following user
    to join {{ name }} {{ type }} in {{ role }} role.

    {% if invitation.civil_number %}
    Civil number: {{ invitation.civil_number }}
    {% endif %}

    {% if invitation.phone_number %}
    Phone number: {{ invitation.phone_number }}
    {% endif %}

    E-mail: {{ invitation.email }}

    {% if invitation.full_name %}
    Full name: {{ invitation.full_name }}
    {% endif %}

    {% if invitation.native_name %}
    Native name: {{ invitation.native_name }}
    {% endif %}

    {% if invitation.organization %}
    Organization: {{ invitation.organization }}
    {% endif %}

    {% if invitation.job_title %}
    Job title: {{ invitation.job_title }}
    {% endif %}

    Please visit the link below to approve invitation: {{ approve_link }}

    Alternatively, you may reject invitation: {{ reject_link }}

```

=== "users/invitation_requested_message.html"

```txt

    <html>
    <head lang="en">
      <meta charset="UTF-8">
      <title>Invitation request</title>
    </head>
    <body>
    <p>
      Hello!
    </p>
    <p>
      {{ sender }} has created invitation request for the following user
      to join {{ name }} {{ type }} in {{ role }} role.
    </p>

    {% if invitation.civil_number %}
      <p>
        Civil number: {{ invitation.civil_number }}
      </p>
    {% endif %}

    {% if invitation.phone_number %}
      <p>
        Phone number: {{ invitation.phone_number }}
      </p>
    {% endif %}

    <p>
      E-mail: {{ invitation.email }}
    </p>

    {% if invitation.full_name %}
      <p>
        Full name: {{ invitation.full_name }}
      </p>
    {% endif %}

    {% if invitation.native_name %}
      <p>
        Native name: {{ invitation.native_name }}
      </p>
    {% endif %}

    {% if invitation.organization %}
      <p>
        Organization: {{ invitation.organization }}
      </p>
    {% endif %}

    {% if invitation.job_title %}
      <p>
        Job title: {{ invitation.job_title }}
      </p>
    {% endif %}

    <p>
      Please <a href="{{ approve_link }}">approve</a> or <a href="{{ reject_link }}">reject</a> invitation.
    </p>
    </body>
    </html>

```

### users.permission_request_rejected

Sent to the user who submitted a permission request to inform them that their request has been rejected.

#### Templates

=== "users/permission_request_rejected_subject.txt"

```txt

    Your permission request has been rejected

```

=== "users/permission_request_rejected_message.txt"

```txt

    Hello!

    Your permission request for {{ permission_request.invitation }} has been rejected.
    {% if permission_request.review_comment %}
    Reviewer comment: {{ permission_request.review_comment }}
    {% endif %}

```

=== "users/permission_request_rejected_message.html"

```txt

    <html>
    <head lang="en">
      <meta charset="UTF-8">
      <title>Your permission request has been rejected</title>
    </head>
    <body>
    <p>
      Hello!
    </p>
    <p>
      Your permission request for {{ permission_request.invitation }} has been rejected.
    </p>
    {% if permission_request.review_comment %}
    <p>
      Reviewer comment: {{ permission_request.review_comment }}
    </p>
    {% endif %}
    </body>
    </html>

```

### users.permission_request_submitted

Sent about a submitted permission request to the organization owners and managers who can approve it, and to the organization's contact and notification emails. Falls back to staff when none of these are available.

#### Templates

=== "users/permission_request_submitted_subject.txt"

```txt

    Permission request has been submitted.

```

=== "users/permission_request_submitted_message.txt"

```txt

    Hello!

    User {{ permission_request.created_by }} with email {{ permission_request.created_by.email }} created permission request for {{ permission_request.invitation }}.

    Please visit the link below to approve or reject permission request: {{ requests_link }}.

```

=== "users/permission_request_submitted_message.html"

```txt

    <html>
    <head lang="en">
      <meta charset="UTF-8">
      <title>Permission request has been submitted.</title>
    </head>
    <body>
    <p>
      Hello!
    </p>
    <p>
      User {{ permission_request.created_by }} with email {{ permission_request.created_by.email }} created permission request for {{ permission_request.invitation }}.
    </p>
    <p>
      Please visit the <a href="{{ requests_link }}">link</a> to approve or reject permission request.
    </p>
    </body>
    </html>

```

### users.proposal_invitation_created

Sent to a user invited to a proposal team so they can accept the invitation.

#### Templates

=== "users/proposal_invitation_created_subject.txt"

```txt

    {% if reminder %}
    REMINDER: Invitation to the proposal "{{ name }}"
    {% else %}
    Invitation to the proposal "{{ name }}"
    {% endif %}

```

=== "users/proposal_invitation_created_message.txt"

```txt

    Hello!

    {{ sender }} has invited you to join the team of the proposal "{{ name }}"{% if call_name %} submitted to the call for proposals "{{ call_name }}"{% endif %} as {{ role }}.
    {% if round_cutoff_time %}
    The submission deadline of the round is {{ round_cutoff_time|date:'d.m.Y H:i' }}.
    {% endif %}
    Please visit the link below to sign up and accept your invitation:
    {{ link }}

    Please note: this invitation expires at {{ invitation.get_expiration_time|date:'d.m.Y H:i' }}!
    {% if scope_link %}
    Once you have accepted it, the proposal is available at:
    {{ scope_link }}
    {% endif %}
    {{ extra_invitation_text }}

```

=== "users/proposal_invitation_created_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Invitation to the proposal "{{ name }}"</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        {{ sender }} has invited you to join the team of the proposal
        "<strong>{{ name }}</strong>"{% if call_name %} submitted to the call for proposals
        "{{ call_name }}"{% endif %} as {{ role }}.<br>
        {% if round_cutoff_time %}The submission deadline of the round is {{ round_cutoff_time|date:'d.m.Y H:i' }}.<br>{% endif %}
        Please visit <a href="{{ link }}">this page</a> to sign up and accept your invitation.
        Please note: this invitation expires at {{ invitation.get_expiration_time|date:'d.m.Y H:i' }}!
    </p>
    {% if scope_link %}
    <p>
        Once you have accepted it, the proposal is available <a href="{{ scope_link }}">here</a>.
    </p>
    {% endif %}
    <p>
        {{ extra_invitation_text }}
    </p>
    </body>
    </html>

```

## WALDUR_MASTERMIND.BOOKING

### booking.notification

Sent to users to notify them about their upcoming bookings.

#### Templates

=== "booking/notification_subject.txt"

```txt

    Reminder about upcoming booking.

```

=== "booking/notification_message.txt"

```txt

    Hello!

    Please do not forget about upcoming booking:
    {% for resource in resources %}
        {{ resource.name }}{% if not forloop.last %}, {% endif %}
    {% endfor %}.

```

=== "booking/notification_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Reminder about upcoming booking.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        Please do not forget about upcoming booking: <br />
        {% for resource in resources %}
            {{ resource.name }}
            {% if not forloop.last %}
                <br />
            {% endif %}
        {% endfor %}
    </p>
    </body>
    </html>

```

## WALDUR_MASTERMIND.INVOICES

### invoices.invoice_emails_changed

Tells organization owners that the addresses receiving the organization's invoices have changed.

#### Templates

=== "invoices/invoice_emails_changed_subject.txt"

```txt

    Invoice recipients changed for {{ organization_name }}

```

=== "invoices/invoice_emails_changed_message.txt"

```txt

    Hello,

    the addresses that receive invoices for {{ organization_name }} have been changed{% if changed_by %} by {{ changed_by }}{% endif %}.

    Before: {% if old_recipients %}{{ old_recipients|join:", " }}{% else %}organization owners{% endif %}
    Now: {% if new_recipients %}{{ new_recipients|join:", " }}{% else %}organization owners{% endif %}

    If you did not expect this change, review the organization's contact settings:
    {{ link }}

```

=== "invoices/invoice_emails_changed_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Invoice recipients changed for {{ organization_name }}</title>
    </head>
    <body>
    <p>
        Hello,
        <br/>
        the addresses that receive invoices for {{ organization_name }} have been changed{% if changed_by %} by {{ changed_by }}{% endif %}.
    </p>
    <p>
        Before: {% if old_recipients %}{{ old_recipients|join:", " }}{% else %}organization owners{% endif %}
        <br/>
        Now: {% if new_recipients %}{{ new_recipients|join:", " }}{% else %}organization owners{% endif %}
    </p>
    <p>
        If you did not expect this change, <a href="{{ link }}">review the organization's contact settings</a>.
    </p>
    </body>
    </html>

```

### invoices.notification

Sent with a new invoice to the organization's invoice emails, or to its owners when none are set. Includes the invoice as a PDF attachment.

#### Templates

=== "invoices/notification_subject.txt"

```txt

    Invoice for {{ customer }}, {{ month }}/{{ year }}

```

=== "invoices/notification_message.txt"

```txt

    Hi,

    Here is the {{ month }}/{{ year }} invoice for {{ customer }}.{% if attached %} It is attached as a PDF, and you can also view it online:{% else %} You can view it online:{% endif %}
    {{ link }}

```

=== "invoices/notification_message.html"

```txt

    <html xmlns="http://www.w3.org/1999/html">
    <head lang="en">
        <meta charset="UTF-8">
        <title>Invoice for {{ customer }}, {{ month }}/{{ year }}</title>
    </head>
    <body>
    <p>
        Hi,
    </p>
    <p>
        Here is the {{ month }}/{{ year }} invoice for {{ customer }}.
        {% if attached %}It is attached as a PDF, and you can also <a href="{{ link }}">view it online</a>.{% else %}You can <a href="{{ link }}">view it online</a>.{% endif %}
    </p>
    </body>
    </html>

```

### invoices.upcoming_ends_notification

Notifies organization owners about an upcoming fixed-price contract ending.

#### Templates

=== "invoices/upcoming_ends_notification_subject.txt"

```txt

    {{ organization_name }}'s fixed price contract {{ contract_number }} is coming to an end

```

=== "invoices/upcoming_ends_notification_message.txt"

```txt

    Hello,

    this is a reminder that {{ organization_name }}'s fixed price contract {{ contract_number }} is ending on {{ end }}.

```

=== "invoices/upcoming_ends_notification_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>{{ organization_name }}'s fixed price contract {{ contract_number }} is coming to an end.</title>
    </head>
    <body>
    <p>
        Hello,
        <br/>
        this is a reminder that {{ organization_name }}'s fixed price contract {{ contract_number }} is ending on {{ end }}.
    </p>
    </body>
    </html>

```

## WALDUR_MASTERMIND.MARKETPLACE

### marketplace.marketplace_resource_create_failed

A notification of a failed resource creation

#### Templates

=== "marketplace/marketplace_resource_create_failed_subject.txt"

```txt

    Resource {{ resource_name }} creation has failed.

```

=== "marketplace/marketplace_resource_create_failed_message.txt"

```txt

    Hello!

    Resource {{ resource_name }} creation has failed.

```

=== "marketplace/marketplace_resource_create_failed_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Resource {{ resource_name }} creation has failed.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        Resource {{ resource_name }} creation has failed.
    </p>
    </body>
    </html>

```

### marketplace.marketplace_resource_create_succeeded

A notification of a successful resource creation

#### Templates

=== "marketplace/marketplace_resource_create_succeeded_subject.txt"

```txt

    Resource {{ resource_name }} has been created.

```

=== "marketplace/marketplace_resource_create_succeeded_message.txt"

```txt

    Hello!

    Resource {{ resource_name }} has been created.

```

=== "marketplace/marketplace_resource_create_succeeded_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Resource {{ resource_name }} has been created.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        Resource {{ resource_name }} has been created.
    </p>
    </body>
    </html>

```

### marketplace.marketplace_resource_terminate_failed

A notification of a failed resource termination

#### Templates

=== "marketplace/marketplace_resource_terminate_failed_subject.txt"

```txt

    Resource {{ resource_name }} deletion has failed.

```

=== "marketplace/marketplace_resource_terminate_failed_message.txt"

```txt

    Hello!

    Resource {{ resource_name }} deletion has failed.

```

=== "marketplace/marketplace_resource_terminate_failed_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Resource {{ resource_name }} deletion has failed.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        Resource {{ resource_name }} deletion has failed.
    </p>
    </body>
    </html>

```

### marketplace.marketplace_resource_terminate_succeeded

A notification of a successful resource termination

#### Templates

=== "marketplace/marketplace_resource_terminate_succeeded_subject.txt"

```txt

    Resource {{ resource_name }} has been deleted.

```

=== "marketplace/marketplace_resource_terminate_succeeded_message.txt"

```txt

    Hello!

    Resource {{ resource_name }} has been deleted.

```

=== "marketplace/marketplace_resource_terminate_succeeded_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Resource {{ resource_name }} has been deleted.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        Resource {{ resource_name }} has been deleted.
    </p>
    </body>
    </html>

```

### marketplace.marketplace_resource_termination_scheduled

Notifies project admins/managers that a resource termination was scheduled.

#### Templates

=== "marketplace/marketplace_resource_termination_scheduled_subject.txt"

```txt

    Resource {{ resource.name }} termination has been scheduled.

```

=== "marketplace/marketplace_resource_termination_scheduled_message.txt"

```txt

    Hello!

    The resource you have - {{ resource.name }} has not been used for the past 3 months. {{ user.full_name }} has scheduled termination of that resource on {{ resource.end_date|date:"SHORT_DATE_FORMAT" }}. If you feel that you still want to keep it, please remove the resource end date {{ resource_url }}.

```

=== "marketplace/marketplace_resource_termination_scheduled_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Resource {{ resource.name }} termination has been scheduled.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        The resource you have - <a href="{{ resource_url }}">{{ resource.name }}</a> has not been used for the past 3 months. {{ user.full_name }} has scheduled termination of that resource on {{ resource.end_date|date:"SHORT_DATE_FORMAT" }}.
        If you feel that you still want to keep it, please <a href="{{ resource_url }}"></a>remove the resource end date</a>.
    </p>
    </body>
    </html>

```

### marketplace.marketplace_resource_termination_scheduled_staff

A notification of a resource termination. The recipients are project administrators and managers.

#### Templates

=== "marketplace/marketplace_resource_termination_scheduled_staff_subject.txt"

```txt

    Resource {{ resource.name }} termination has been scheduled.

```

=== "marketplace/marketplace_resource_termination_scheduled_staff_message.txt"

```txt

    Hello!

    The resource you have - {{ resource.name }} has not been used for the past 3 months. {{ user.full_name }} has scheduled termination of that resource on {{ resource.end_date|date:"SHORT_DATE_FORMAT" }}. If you feel that you still want to keep it, please remove the resource end date {{ resource_url }}.

```

=== "marketplace/marketplace_resource_termination_scheduled_staff_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Resource {{ resource.name }} termination has been scheduled.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        The resource you have - <a href="{{ resource_url }}">{{ resource.name }}</a> has not been used for the past 3 months. {{ user.full_name }} has scheduled termination of that resource on {{ resource.end_date|date:"SHORT_DATE_FORMAT" }}.
        If you feel that you still want to keep it, please <a href="{{ resource_url }}"></a>remove the resource end date</a>.
    </p>
    </body>
    </html>

```

### marketplace.marketplace_resource_update_failed

A notification of failed resource update

#### Templates

=== "marketplace/marketplace_resource_update_failed_subject.txt"

```txt

    Resource {{ resource_name }} update has failed.

```

=== "marketplace/marketplace_resource_update_failed_message.txt"

```txt

    Hello!

    Resource {{ resource_name }} update has failed.

```

=== "marketplace/marketplace_resource_update_failed_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Resource {{ resource_name }} update has failed.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        Resource {{ resource_name }} update has failed.
    </p>
    </body>
    </html>

```

### marketplace.marketplace_resource_update_limits_failed

A notification of failed resource limits update

#### Templates

=== "marketplace/marketplace_resource_update_limits_failed_subject.txt"

```txt

    Resource {{ resource_name }} limits update has failed.

```

=== "marketplace/marketplace_resource_update_limits_failed_message.txt"

```txt

    Hello!

    Resource {{ resource_name }} limits update has failed.

```

=== "marketplace/marketplace_resource_update_limits_failed_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Resource {{ resource_name }} limits update has failed.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        Resource {{ resource_name }} limits update has failed.
    </p>
    </body>
    </html>

```

### marketplace.marketplace_resource_update_limits_succeeded

A notification of a successful resource limit update. The recipients are all the users in the project.

#### Templates

=== "marketplace/marketplace_resource_update_limits_succeeded_subject.txt"

```txt

    Resource {{ resource_name }} limits have been updated.

```

=== "marketplace/marketplace_resource_update_limits_succeeded_message.txt"

```txt

    Hello!

    Following request from {{ order_user }}, resource {{ resource_name }} limits have been updated from:
        {{ resource_old_limits }}
    to:
        {{ resource_limits }}.

    {% if support_email or support_phone %}
    If you have any additional questions, please contact support.
    {% if support_email %}
    Email: {{ support_email }}
    {% endif %}
    {% if support_phone %}
    Phone: {{ support_phone }}
    {% endif %}
    {% endif %}

```

=== "marketplace/marketplace_resource_update_limits_succeeded_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Resource {{ resource_name }} limits have been updated.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        Following request from {{ order_user }}, resource {{ resource_name }} limits have been updated from:<br>
        <blockquote>
            {{ resource_old_limits }}
        </blockquote>
        to:
        <blockquote>
            {{ resource_limits }}
        </blockquote>
    </p>
    {% if support_email or support_phone %}
    <p>
        If you have any additional questions, please contact support.
    </p>
    {% if support_email %}
    <p>
        Email: {{ support_email }}
    </p>
    {% endif %}
    {% if support_phone %}
    <p>
        Phone: {{ support_phone }}
    </p>
    {% endif %}
    {% endif %}
    </body>
    </html>

```

### marketplace.marketplace_resource_update_succeeded

A notification of a successful resource plan update. The recipients are all the users in the project.

#### Templates

=== "marketplace/marketplace_resource_update_succeeded_subject.txt"

```txt

    Resource {{ resource_name }} has been updated.

```

=== "marketplace/marketplace_resource_update_succeeded_message.txt"

```txt

    Hello!

    Following request from {{ order_user }}, resource {{ resource_name }} has been updated.

    {% if resource_old_plan %}
    The plan has been changed from {{ resource_old_plan }} to {{ resource_plan }}.
    {% if billing_consequence %}{{ billing_consequence }}{% endif %}
    {% endif %}

    {% if support_email or support_phone %}
    If you have any additional questions, please contact support.
    {% if support_email %}
    Email: {{ support_email }}
    {% endif %}
    {% if support_phone %}
    Phone: {{ support_phone }}
    {% endif %}
    {% endif %}

```

=== "marketplace/marketplace_resource_update_succeeded_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Resource {{ resource_name }} has been updated.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        Following request from {{ order_user }}, resource {{ resource_name }} has been updated.
    </p>
    {% if resource_old_plan %}
    <p>
        The plan has been changed from {{ resource_old_plan }} to {{ resource_plan }}.
    </p>
    {% if billing_consequence %}
    <p>
        {{ billing_consequence }}
    </p>
    {% endif %}
    {% endif %}
    {% if support_email or support_phone %}
    <p>
        If you have any additional questions, please contact support.
    </p>
    {% if support_email %}
    <p>
        Email: {{ support_email }}
    </p>
    {% endif %}
    {% if support_phone %}
    <p>
        Phone: {{ support_phone }}
    </p>
    {% endif %}
    {% endif %}
    </body>
    </html>

```

### marketplace.notification_about_project_ending

Notifies project users about a resource that is nearing its end date.

#### Templates

=== "marketplace/notification_about_project_ending_subject.txt"

```txt

    {% if resources_follow_project_end %}{% if count_projects > 1 %}Your {{ count_projects }} projects{% else %}Project{% endif %} will be deleted on {{ end_date|date:'d/m/Y' }}.{% else %}{% if count_projects > 1 %}Your {{ count_projects }} projects reach their end date{% else %}Project reaches its end date{% endif %} on {{ end_date|date:'d/m/Y' }}.{% endif %}

```

=== "marketplace/notification_about_project_ending_message.txt"

```txt

    Hello {{ user.full_name }}!

    {% if resources_follow_project_end %}The following projects will have their resources terminated {% if delta == 1 %} tomorrow {% else %} in {{ delta }} days{% endif %} (on {{ end_date|date:'d/m/Y' }}):{% else %}The following projects reach their end date {% if delta == 1 %} tomorrow {% else %} in {{ delta }} days{% endif %} (on {{ end_date|date:'d/m/Y' }}):{% endif %}

    {% for project in projects %}
        - {{ project.name }} ({{ project.url }}){% if project.grace_period_days %}
          End date: {{ project.end_date|date:'d/m/Y' }} | Grace period: {{ project.grace_period_days }} days | Termination date: {{ project.effective_end_date|date:'d/m/Y' }}{% endif %}{% if not resources_follow_project_end %}{% if project.resources_on_project_date %}
          {{ project.resources_on_project_date }} resource{{ project.resources_on_project_date|pluralize }} terminate{{ project.resources_on_project_date|pluralize:"s," }} on the project end date.{% endif %}
    {% for group in project.termination_groups %}
          {% if group.past_due %}{{ group.resource_count }} resource{{ group.resource_count|pluralize }} of {{ group.offering_name }} {{ group.resource_count|pluralize:"is,are" }} being terminated (due {{ group.termination_date|date:'d/m/Y' }}).{% else %}{{ group.resource_count }} resource{{ group.resource_count|pluralize }} of {{ group.offering_name }} terminate{{ group.resource_count|pluralize:"s," }} on {{ group.termination_date|date:'d/m/Y' }}.{% endif %}
    {% endfor %}{% endif %}
    {% endfor %}

    {% if resources_follow_project_end %}End of the project will lead to termination of all resources in the project.{% else %}Resources terminate on the dates above. The project is removed once its end date has passed and no resource is left.{% endif %}
    If you are aware of that, then no actions are needed from your side.
    If you need to update project end date, please update it in project details.

    Thank you!

```

=== "marketplace/notification_about_project_ending_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Projects will be deleted.</title>
    </head>
    <body>
    <p>Hello {{ user.full_name }}!</p>
    <p>{% if resources_follow_project_end %}The following projects will have their resources terminated {% if delta == 1 %} tomorrow {% else %} in {{ delta }} days{% endif %} (on {{ end_date|date:'d/m/Y' }}):{% else %}The following projects reach their end date {% if delta == 1 %} tomorrow {% else %} in {{ delta }} days{% endif %} (on {{ end_date|date:'d/m/Y' }}):{% endif %}</p>
    <ul>
    {% for project in projects %}
        <li>
            <a href="{{ project.url }}">{{ project.name }}</a>
            {% if project.grace_period_days %}
            <br /><small>End date: {{ project.end_date|date:'d/m/Y' }} | Grace period: {{ project.grace_period_days }} days | Termination date: {{ project.effective_end_date|date:'d/m/Y' }}</small>
            {% endif %}
            {% if not resources_follow_project_end %}
            {% if project.resources_on_project_date %}
            <br />{{ project.resources_on_project_date }} resource{{ project.resources_on_project_date|pluralize }} terminate{{ project.resources_on_project_date|pluralize:"s," }} on the project end date.
            {% endif %}
            {% for group in project.termination_groups %}
            <br />{% if group.past_due %}{{ group.resource_count }} resource{{ group.resource_count|pluralize }} of {{ group.offering_name }} {{ group.resource_count|pluralize:"is,are" }} being terminated (due {{ group.termination_date|date:'d/m/Y' }}).{% else %}{{ group.resource_count }} resource{{ group.resource_count|pluralize }} of {{ group.offering_name }} terminate{{ group.resource_count|pluralize:"s," }} on {{ group.termination_date|date:'d/m/Y' }}.{% endif %}
            {% endfor %}
            {% endif %}
        </li>
    {% endfor %}
    </ul>
    <p>
        {% if resources_follow_project_end %}End of the project will lead to termination of all resources in the project.{% else %}Resources terminate on the dates above. The project is removed once its end date has passed and no resource is left.{% endif %}<br />
        If you are aware of that, then no actions are needed from your side. <br />
        If you need to update project end date, please update it in project details.
    </p>
    <p>Thank you!</p>
    </body>
    </html>

```

### marketplace.notification_about_resource_ending

A notification about resource ending. The recipients are project managers and customer owners.

#### Templates

=== "marketplace/notification_about_resource_ending_subject.txt"

```txt

    Resource {{ resource.name }} will be deleted.

```

=== "marketplace/notification_about_resource_ending_message.txt"

```txt

    Dear {{ user.full_name }},

    Termination date of your {{ resource.name }} is approaching and it will be deleted{% if delta == 1 %} tomorrow {% else %} in {{ delta }} days{% endif %}.
    If you are aware of that, then no actions are needed from your side.
    If you need to update resource end date, please update it in resource details {{ resource_url }}.

    Thank you!

```

=== "marketplace/notification_about_resource_ending_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Resource {{ resource.name }} will be deleted.</title>
    </head>
    <body>
    <p>Dear {{ user.full_name }},</p>

    <p>
        Termination date of your {{ resource.name }} is approaching and it will be
        deleted{% if delta == 1 %} tomorrow {% else %} in {{ delta }} days{% endif %}.<br />
        If you are aware of that, then no actions are needed from your side. <br />
        If you need to update resource end date, please update it in resource details {{ resource_url }}.
    </p>

    <p>Thank you!</p>
    </body>
    </html>

```

### marketplace.notification_about_stale_resources

Notifies organization owners about active resources that have not generated costs recently.

#### Templates

=== "marketplace/notification_about_stale_resources_subject.txt"

```txt

    Reminder about stale resources.

```

=== "marketplace/notification_about_stale_resources_message.txt"

```txt

    Hello!

    We noticed that you have stale resources that have not cost you anything for the last 3 months.
    Perhaps some of them are not needed any more?

    The resource names are:
    {% for resource in resources %}
        {{ resource.resource.name }} {{ resource.resource_url }}
    {% endfor %}
    Thank you!

```

=== "marketplace/notification_about_stale_resources_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Reminder about stale resources.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        We noticed that you have stale resources that have not cost you anything for the last 3 months. <br />
        Perhaps some of them are not needed any more?<br />

        The resource names are:
        <ul>
            {% for resource in resources %}
                <li><a href='{{ resource.resource_url }}'>{{ resource.resource.name }}</a></li>
            {% endfor %}
        </ul>
        Thank you!
    </p>
    </body>
    </html>

```

### marketplace.notification_resource_end_date_change_request_approved

Notifies the requester when their resource end date change request is approved.

#### Templates

=== "marketplace/notification_resource_end_date_change_request_approved_subject.txt"

```txt

    End date change request approved for resource {{ resource_end_date_change_request.resource.name }}

```

=== "marketplace/notification_resource_end_date_change_request_approved_message.txt"

```txt

    {% with request=resource_end_date_change_request resource=resource_end_date_change_request.resource %}Hello!

    Your request to change the end date of resource {{ resource.name }} in project {{ resource.project.name }} has been approved{% if request.reviewed_by %} by {{ request.reviewed_by.full_name|default:request.reviewed_by.username }}{% endif %}.

    The new end date is {{ request.requested_end_date|date:"Y-m-d" }}.
    {% if request.review_comment %}Review comment: {{ request.review_comment }}
    {% endif %}
    You can view the resource here:
    {{ resource_url }}

    Thank you!{% endwith %}

```

=== "marketplace/notification_resource_end_date_change_request_approved_message.html"

```txt

    {% with request=resource_end_date_change_request resource=resource_end_date_change_request.resource %}<p>Hello!</p>
    <p>Your request to change the end date of resource <strong>{{ resource.name }}</strong> in project <strong>{{ resource.project.name }}</strong> has been approved{% if request.reviewed_by %} by {{ request.reviewed_by.full_name|default:request.reviewed_by.username }}{% endif %}.</p>
    <p>The new end date is <strong>{{ request.requested_end_date|date:"Y-m-d" }}</strong>.</p>
    {% if request.review_comment %}<p>Review comment: {{ request.review_comment }}</p>{% endif %}
    <p>You can <a href="{{ resource_url }}">view the resource here</a>.</p>
    <p>Thank you!</p>{% endwith %}

```

### marketplace.notification_resource_end_date_change_request_created

Notifies users who may set the resource end date when someone requests to change it.

#### Templates

=== "marketplace/notification_resource_end_date_change_request_created_subject.txt"

```txt

    End date change request for resource {{ resource_end_date_change_request.resource.name }}

```

=== "marketplace/notification_resource_end_date_change_request_created_message.txt"

```txt

    {% with request=resource_end_date_change_request resource=resource_end_date_change_request.resource %}Hello!

    {% if request.created_by %}{{ request.created_by.full_name|default:request.created_by.username }}{% if request.created_by.email %} ({{ request.created_by.email }}){% endif %}{% else %}A project member{% endif %} has requested to change the end date of a resource.

    Resource: {{ resource.name }}
    Project: {{ resource.project.name }}
    Organization: {{ resource.project.customer.name }}
    Current end date: {{ resource.end_date|date:"Y-m-d"|default:"not set" }}
    Requested end date: {{ request.requested_end_date|date:"Y-m-d" }}
    {% if request.comment %}Comment: {{ request.comment }}
    {% endif %}
    Please review and approve or reject the request:
    {{ resource_url }}

    Thank you!{% endwith %}

```

=== "marketplace/notification_resource_end_date_change_request_created_message.html"

```txt

    {% with request=resource_end_date_change_request resource=resource_end_date_change_request.resource %}<p>Hello!</p>
    <p>{% if request.created_by %}{{ request.created_by.full_name|default:request.created_by.username }}{% if request.created_by.email %} ({{ request.created_by.email }}){% endif %}{% else %}A project member{% endif %} has requested to change the end date of a resource.</p>
    <table>
        <tr><td>Resource:</td><td><strong>{{ resource.name }}</strong></td></tr>
        <tr><td>Project:</td><td>{{ resource.project.name }}</td></tr>
        <tr><td>Organization:</td><td>{{ resource.project.customer.name }}</td></tr>
        <tr><td>Current end date:</td><td>{{ resource.end_date|date:"Y-m-d"|default:"not set" }}</td></tr>
        <tr><td>Requested end date:</td><td><strong>{{ request.requested_end_date|date:"Y-m-d" }}</strong></td></tr>
        {% if request.comment %}<tr><td>Comment:</td><td>{{ request.comment }}</td></tr>{% endif %}
    </table>
    <p>Please <a href="{{ resource_url }}">review and approve or reject the request</a>.</p>
    <p>Thank you!</p>{% endwith %}

```

### marketplace.notification_resource_end_date_change_request_rejected

Notifies the requester when their resource end date change request is rejected.

#### Templates

=== "marketplace/notification_resource_end_date_change_request_rejected_subject.txt"

```txt

    End date change request rejected for resource {{ resource_end_date_change_request.resource.name }}

```

=== "marketplace/notification_resource_end_date_change_request_rejected_message.txt"

```txt

    {% with request=resource_end_date_change_request resource=resource_end_date_change_request.resource %}Hello!

    Your request to change the end date of resource {{ resource.name }} in project {{ resource.project.name }} to {{ request.requested_end_date|date:"Y-m-d" }} has been rejected{% if request.reviewed_by %} by {{ request.reviewed_by.full_name|default:request.reviewed_by.username }}{% endif %}.

    The end date remains {{ resource.end_date|date:"Y-m-d"|default:"not set" }}.
    {% if request.review_comment %}Review comment: {{ request.review_comment }}
    {% endif %}
    You can view the resource here:
    {{ resource_url }}

    Thank you!{% endwith %}

```

=== "marketplace/notification_resource_end_date_change_request_rejected_message.html"

```txt

    {% with request=resource_end_date_change_request resource=resource_end_date_change_request.resource %}<p>Hello!</p>
    <p>Your request to change the end date of resource <strong>{{ resource.name }}</strong> in project <strong>{{ resource.project.name }}</strong> to <strong>{{ request.requested_end_date|date:"Y-m-d" }}</strong> has been rejected{% if request.reviewed_by %} by {{ request.reviewed_by.full_name|default:request.reviewed_by.username }}{% endif %}.</p>
    <p>The end date remains <strong>{{ resource.end_date|date:"Y-m-d"|default:"not set" }}</strong>.</p>
    {% if request.review_comment %}<p>Review comment: {{ request.review_comment }}</p>{% endif %}
    <p>You can <a href="{{ resource_url }}">view the resource here</a>.</p>
    <p>Thank you!</p>{% endwith %}

```

### marketplace.notification_resource_limit_change_request_approved

Notifies the requester when their resource limit change request is approved.

#### Templates

=== "marketplace/notification_resource_limit_change_request_approved_subject.txt"

```txt

    Resource limit change request approved for {{ resource_limit_change_request.resource.name }}

```

=== "marketplace/notification_resource_limit_change_request_approved_message.txt"

```txt

    Hello!

    Your request to change limits of resource {{ resource_limit_change_request.resource.name }} has been approved.

    A marketplace order has been created to apply the new limits. You can track its progress here:
    {{ resource_url }}

    Thank you!

```

=== "marketplace/notification_resource_limit_change_request_approved_message.html"

```txt

    <p>Hello!</p>
    <p>Your request to change limits of resource <strong>{{ resource_limit_change_request.resource.name }}</strong> has been approved.</p>
    <p>A marketplace order has been created to apply the new limits. You can <a href="{{ resource_url }}">track its progress here</a>.</p>
    <p>Thank you!</p>

```

### marketplace.notification_resource_limit_change_request_created

Notifies organization owners when a project member requests a resource limit change.

#### Templates

=== "marketplace/notification_resource_limit_change_request_created_subject.txt"

```txt

    Resource limit change request for {{ resource_limit_change_request.resource.name }}

```

=== "marketplace/notification_resource_limit_change_request_created_message.txt"

```txt

    Hello!

    {{ resource_limit_change_request.created_by.full_name }} has requested to change limits of resource {{ resource_limit_change_request.resource.name }} in project {{ resource_limit_change_request.resource.project.name }}.

    Requested limits: {{ resource_limit_change_request.requested_limits }}

    Please review and approve or reject the request:
    {{ resource_url }}

    Thank you!

```

=== "marketplace/notification_resource_limit_change_request_created_message.html"

```txt

    <p>Hello!</p>
    <p>{{ resource_limit_change_request.created_by.full_name }} has requested to change limits of resource <strong>{{ resource_limit_change_request.resource.name }}</strong> in project <strong>{{ resource_limit_change_request.resource.project.name }}</strong>.</p>
    <p>Please <a href="{{ resource_url }}">review and approve or reject the request</a>.</p>
    <p>Thank you!</p>

```

### marketplace.notification_resource_limit_change_request_rejected

Notifies the requester when their resource limit change request is rejected.

#### Templates

=== "marketplace/notification_resource_limit_change_request_rejected_subject.txt"

```txt

    Resource limit change request rejected for {{ resource_limit_change_request.resource.name }}

```

=== "marketplace/notification_resource_limit_change_request_rejected_message.txt"

```txt

    Hello!

    Your request to change limits of resource {{ resource_limit_change_request.resource.name }} has been rejected.

    {% if resource_limit_change_request.review_comment %}Review comment: {{ resource_limit_change_request.review_comment }}{% endif %}

    You can view the resource here:
    {{ resource_url }}

    Thank you!

```

=== "marketplace/notification_resource_limit_change_request_rejected_message.html"

```txt

    <p>Hello!</p>
    <p>Your request to change limits of resource <strong>{{ resource_limit_change_request.resource.name }}</strong> has been rejected.</p>
    {% if resource_limit_change_request.review_comment %}<p>Review comment: {{ resource_limit_change_request.review_comment }}</p>{% endif %}
    <p>You can <a href="{{ resource_url }}">view the resource here</a>.</p>
    <p>Thank you!</p>

```

### marketplace.notification_to_user_that_order_been_rejected

Notification to user whose order been rejected.

#### Templates

=== "marketplace/notification_to_user_that_order_been_rejected_subject.txt"

```txt

    Your order to {{ order_type }} a resource {{ order.resource.name }} has been rejected.

```

=== "marketplace/notification_to_user_that_order_been_rejected_message.txt"

```txt

    Hello!

    Your order {{ link }} to {{ order_type }} a resource {{ order.resource.name }} has been rejected.
    {% if order.consumer_rejection_comment %}
    Consumer rejection reason: {{ order.consumer_rejection_comment }}
    {% endif %}
    {% if order.provider_rejection_comment %}
    Provider rejection reason: {{ order.provider_rejection_comment }}
    {% endif %}

```

=== "marketplace/notification_to_user_that_order_been_rejected_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Your order has been rejected.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        Your <a href="{{ link }}">order</a> to {{ order_type }} a resource {{ order.resource.name }} has been rejected.
    </p>
    {% if order.consumer_rejection_comment %}
    <p>
        Consumer rejection reason: {{ order.consumer_rejection_comment }}
    </p>
    {% endif %}
    {% if order.provider_rejection_comment %}
    <p>
        Provider rejection reason: {{ order.provider_rejection_comment }}
    </p>
    {% endif %}
    </body>
    </html>

```

### marketplace.notification_usages

A notification about usages. The recipients are organization owners.

#### Templates

=== "marketplace/notification_usages_subject.txt"

```txt

    Reminder about missing usage reports.

```

=== "marketplace/notification_usages_message.txt"

```txt

    Hello!

    Please do not forget to add usage for the resources you provide:
    {% regroup resources by offering as offering_list %}{% for offering in offering_list %}
    {{forloop.counter}}. {{ offering.grouper.name }}:{% for resource in offering.list %}
        - {{ resource.name }}
    {% endfor %}{% endfor %}
    You can submit resource usage via API or do it manually at {{ public_resources_url }}.

```

=== "marketplace/notification_usages_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Reminder about missing usage reports.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>Please do not forget to add usage for the resources you provide:</p>
    {% regroup resources by offering as offering_list %}

    <ol>
    {% for offering in offering_list %}
        <li>
            {{ offering.grouper.name }}:
            <ul>
                {% for resource in offering.list %}
                <li>{{ resource.name }}</li>
                {% endfor %}
            </ul>
        </li>
    {% endfor %}
    </ol>

    <p>
        You can submit resource usage via API or do it <a href='{{ public_resources_url }}'>manually</a>.
    </p>
    </body>
    </html>

```

### marketplace.notify_about_new_order

Notifies the recipients configured on the offering about every new order for it, once the consumer side has approved the order or straight away if it needs no consumer approval.

#### Templates

=== "marketplace/notify_about_new_order_subject.txt"

```txt

    A new {{ order_type }} order for {{ order.offering.name }} has been placed by {{ order.created_by.get_full_name|default:"a user" }}.

```

=== "marketplace/notify_about_new_order_message.txt"

```txt

    Hello!

    {{ order.created_by.get_full_name|default:"A user" }} has placed a new {{ order_type }} order for {{ order.offering.name }}
    in project {{ order.project.name }} of organization {{ order.project.customer.name }}.
    {% if order_attributes %}
    Requested configuration:
    {% for label, value in order_attributes %}* {{ label }}: {{ value }}
    {% endfor %}{% endif %}{% if order_limits %}
    Requested limits:
    {% for label, value in order_limits %}* {{ label }}: {{ value }}
    {% endfor %}{% endif %}
    Please visit {{ order_url }} to find out more details.

```

=== "marketplace/notify_about_new_order_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>A new {{ order_type }} order for {{ order.offering.name }} has been placed by {{ order.created_by.get_full_name|default:"a user" }}.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        {{ order.created_by.get_full_name|default:"A user" }} has placed a new {{ order_type }} order for {{ order.offering.name }}
        in project {{ order.project.name }} of organization {{ order.project.customer.name }}.
    </p>
    {% if order_attributes %}
    <p>
        Requested configuration:
    </p>
    <ul>
        {% for label, value in order_attributes %}<li>{{ label|escape }}: {{ value|escape }}</li>
        {% endfor %}
    </ul>
    {% endif %}
    {% if order_limits %}
    <p>
        Requested limits:
    </p>
    <ul>
        {% for label, value in order_limits %}<li>{{ label|escape }}: {{ value|escape }}</li>
        {% endfor %}
    </ul>
    {% endif %}
    <p>
        Please visit <a href="{{ order_url }}">{{ site_name }}</a> to find out more details.
    </p>
    </body>
    </html>

```

### marketplace.notify_consumer_about_pending_order

Notifies project members with approval permissions about a pending order.

#### Templates

=== "marketplace/notify_consumer_about_pending_order_subject.txt"

```txt

    A new order by {{ order.created_by.get_full_name }} is waiting for approval.

```

=== "marketplace/notify_consumer_about_pending_order_message.txt"

```txt

    Hello!

    A new order by {{ order.created_by.get_full_name }} is waiting for approval.

```

=== "marketplace/notify_consumer_about_pending_order_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>A new order by {{ order.created_by.get_full_name }} is waiting for approval.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        Please visit <a href="{{ order_link }}">{{ site_name }}</a> to find out more details.
    </p>
    </body>
    </html>

```

### marketplace.notify_consumer_about_provider_info

Notifies the order creator when the provider sends a message on a pending order.

#### Templates

=== "marketplace/notify_consumer_about_provider_info_subject.txt"

```txt

    Message from provider regarding your order for {{ order.offering.name }}{% if order.resource %} ({{ order.resource.name }}){% endif %}

```

=== "marketplace/notify_consumer_about_provider_info_message.txt"

```txt

    Hello!

    Service provider has sent a message regarding your order for {{ order.offering.name }}{% if order.resource %} ({{ order.resource.name }}){% endif %}.

    Please visit {{ order_url }} to find out more details.

```

=== "marketplace/notify_consumer_about_provider_info_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Message from provider regarding your order for {{ order.offering.name }}</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        Service provider has sent a message regarding your order
        for <b>{{ order.offering.name }}</b>{% if order.resource %} ({{ order.resource.name }}){% endif %}.
    </p>
    <p>
        Please visit <a href="{{ order_url }}">{{ site_name }}</a> to find out more details.
    </p>
    </body>
    </html>

```

### marketplace.notify_provider_about_consumer_info

Notifies the provider when the consumer responds with a message on a pending order.

#### Templates

=== "marketplace/notify_provider_about_consumer_info_subject.txt"

```txt

    Response from {{ order.created_by.get_full_name }} regarding order for {{ order.offering.name }}{% if order.resource %} ({{ order.resource.name }}){% endif %}

```

=== "marketplace/notify_provider_about_consumer_info_message.txt"

```txt

    Hello!

    {{ order.created_by.get_full_name }} has responded to your message regarding an order for {{ order.offering.name }}{% if order.resource %} ({{ order.resource.name }}){% endif %}.

    Please visit {{ order_url }} to find out more details.

```

=== "marketplace/notify_provider_about_consumer_info_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Response from {{ order.created_by.get_full_name }} regarding order for {{ order.offering.name }}</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        <b>{{ order.created_by.get_full_name }}</b> has responded to your message regarding an order
        for <b>{{ order.offering.name }}</b>{% if order.resource %} ({{ order.resource.name }}){% endif %}.
    </p>
    <p>
        Please visit <a href="{{ order_url }}">{{ site_name }}</a> to find out more details.
    </p>
    </body>
    </html>

```

### marketplace.notify_provider_about_pending_order

Notifies service provider owners about a pending order for their offering.

#### Templates

=== "marketplace/notify_provider_about_pending_order_subject.txt"

```txt

    A new order by {{ order.created_by.get_full_name }} is waiting for approval.

```

=== "marketplace/notify_provider_about_pending_order_message.txt"

```txt

    Hello!

    A new order by {{ order.created_by.get_full_name }} is waiting for approval.

```

=== "marketplace/notify_provider_about_pending_order_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>A new order by {{ order.created_by.get_full_name }} is waiting for approval.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        Please visit <a href="{{ order_url }}">{{ site_name }}</a> to find out more details.
    </p>
    </body>
    </html>

```

### marketplace.tos_consent_required

Notifies user that ToS consent is required to access a resource.

#### Templates

=== "marketplace/tos_consent_required_subject.txt"

```txt

    Action required: Accept Terms of Service for {{ offering.name }}

```

=== "marketplace/tos_consent_required_message.txt"

```txt

    Hello {{ user.full_name }},

    You have been granted access to {{ offering.name }}, which requires you to accept the Terms of Service.

    Before you can use this offering, please review and accept the Terms of Service:

    Terms of Service: {{ terms_of_service_link }}

    To manage your ToS consents, please visit your profile:
    {{ tos_management_url }}

    Once you've accepted, you can access all resources from this offering through your project dashboard.

    Thank you,
    {{ site_name }} Team

```

=== "marketplace/tos_consent_required_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
        <p>Hello {{ user.full_name }},</p>

        <p>You have been granted access to <strong>{{ offering.name }}</strong>, which requires you to accept the <a href="{{ terms_of_service_link }}" style="color: #007bff; text-decoration: underline;">Terms of Service</a>.</p>

        <p>Before you can use this offering, please review and accept the Terms of Service.</p>

        <p>
            <a href="{{ tos_management_url }}" style="display: inline-block; padding: 10px 20px; background-color: #28a745; color: white; text-decoration: none; border-radius: 5px;">
                Manage ToS Consents
            </a>
        </p>

        <p>Once you've accepted, you can access all resources from this offering through your project dashboard.</p>

        <p>
            Thank you,<br>
            {{ site_name }} Team
        </p>
    </body>
    </html>

```

### marketplace.tos_reconsent_required

Notifies user that ToS has been updated and re-consent is required.

#### Templates

=== "marketplace/tos_reconsent_required_subject.txt"

```txt

    Action required: Updated Terms of Service for {{ offering.name }}

```

=== "marketplace/tos_reconsent_required_message.txt"

```txt

    Hello {{ user.full_name }},

    The Terms of Service for {{ offering.name }} have been updated from version {{ old_version }} to version {{ new_version }}.

    You need to review and re-accept the updated Terms of Service to continue accessing this offering.

    View updated Terms of Service: {{ terms_of_service_link }}

    To manage your consents, please visit your profile:
    {{ tos_management_url }}

    Thank you for your attention to this matter.

    {{ site_name }} Team

```

=== "marketplace/tos_reconsent_required_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
        <p>Hello {{ user.full_name }},</p>

        <p>The Terms of Service for <strong>{{ offering.name }}</strong> have been updated from version <strong>{{ old_version }}</strong> to version <strong>{{ new_version }}</strong>.</p>

        <p>You need to review and re-accept the updated Terms of Service to continue accessing this offering.</p>

        <p><a href="{{ terms_of_service_link }}" style="color: #007bff;">View Updated Terms of Service</a></p>

        <p>
            <a href="{{ tos_management_url }}" style="display: inline-block; padding: 10px 20px; background-color: #28a745; color: white; text-decoration: none; border-radius: 5px;">
                Manage ToS Consents
            </a>
        </p>

        <p>Thank you for your attention to this matter.</p>

        <p>
            {{ site_name }} Team
        </p>
    </body>
    </html>

```

## WALDUR_MASTERMIND.MARKETPLACE_REMOTE

### marketplace_remote.notification_about_pending_project_updates

A notification about pending project updates. The recipients are customer owners

#### Templates

=== "marketplace_remote/notification_about_pending_project_updates_subject.txt"

```txt

    Reminder about pending project updates.

```

=== "marketplace_remote/notification_about_pending_project_updates_message.txt"

```txt

    Hello!

    We noticed that you have pending project update requests.
    Perhaps you would like to have a look at them?

    The project is:
        {{ project_update_request.project.name }} {{ project_url }}
    Thank you!

```

=== "marketplace_remote/notification_about_pending_project_updates_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Reminder about pending project updates.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        We noticed that you have pending project update requests.<br />
        Perhaps you would like to have a look at them?<br />

        The project is:
        <ul>
            <li><a href='{{ project_url }}'>{{ project_update_request.project.name }}</a></li>
        </ul>
        Thank you!
    </p>
    </body>
    </html>

```

### marketplace_remote.notification_about_project_details_update

Notifies users about a completed project update request, detailing the changes.

#### Templates

=== "marketplace_remote/notification_about_project_details_update_subject.txt"

```txt

    A notification about project details update.

```

=== "marketplace_remote/notification_about_project_details_update_message.txt"

```txt

    Hello!

    We would like to notify you about recent updates in project details.
    Perhaps you would like to have a look at them?

    The project is:
        {{ new_name }} {{ project_url }}

        Details after the update are below:
            {% if new_description %}
                Old description: {{ old_description }}
                New description: {{ new_description }}
            {% endif %}

            {% if new_name %}
                Old name: {{ old_name }}
                New name: {{ new_name }}
            {% endif %}

            {% if new_end_date %}
               Old end date: {{ old_end_date }}
               New end date: {{ new_end_date }}
            {% endif %}

            {% if new_oecd_fos_2007_code %}
               Old OECD FOS 2007 code: {{ old_oecd_fos_2007_code }}
               New OECD FOS 2007 code: {{ new_oecd_fos_2007_code }}
            {% endif %}

            {% if new_is_industry %}
               Old is_industry: {{ old_is_industry }}
               New is_industry: {{ new_is_industry }}
            {% endif %}

        Reviewed by: {{ reviewed_by }}
    Thank you!

```

=== "marketplace_remote/notification_about_project_details_update_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>A notification about project details update.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        We would like to notify you about recent updates in project details.<br />
        Perhaps you would like to have a look at them?<br />

        The project is:
        <ul>
            <li><a href='{{ project_url }}'>{{ new_name }}</a></li>
        </ul>

        <div>
            Details after the update are below:
            <ul>
                {% if new_description %}
                    <li>Old description: {{ old_description }}</li>
                    <li>New description: {{ new_description }}</li>
                {% endif %}

                {% if new_name %}
                    <li>Old name: {{ old_name }}</li>
                    <li>New name: {{ new_name }}</li>
                {% endif %}

                {% if new_end_date %}
                    <li>Old end date: {{ old_end_date }}</li>
                    <li>New end date: {{ new_end_date }}</li>
                {% endif %}

                {% if new_oecd_fos_2007_code %}
                    <li>Old OECD FOS 2007 code: {{ old_oecd_fos_2007_code }}</li>
                    <li>New OECD FOS 2007 code: {{ new_oecd_fos_2007_code }}</li>
                {% endif %}

                {% if new_is_industry %}
                    <li>Old is_industry: {{ old_is_industry }}</li>
                    <li>New is_industry: {{ new_is_industry }}</li>
                {% endif %}
                <li>Reviewed by: {{ reviewed_by }}</li>
            </ul>

        </div>
        Thank you!
    </p>
    </body>
    </html>

```

### marketplace_remote.resource_end_date_pulled_from_remote

Notification sent when a resource's end date is automatically updated from the remote allocation system because the local date was in the past.

#### Templates

=== "marketplace_remote/resource_end_date_pulled_from_remote_subject.txt"

```txt

    Resource {{ resource.name }} end date updated automatically.

```

=== "marketplace_remote/resource_end_date_pulled_from_remote_message.txt"

```txt

    Hello!

    The end date of resource {{ resource.name }} in project {{ resource.project.name }} has been updated automatically.

    Previous end date: {{ old_end_date }}
    New end date: {{ new_end_date }}

    Reason: The local end date was in the past and has been synced from the central allocation system.

    You can view the resource here: {{ resource_url }}
    {% if remote_events %}
    Recent related events from the central system:
    {% for event in remote_events %}  - {{ event.message }}
    {% endfor %}{% endif %}
    Thank you!

```

=== "marketplace_remote/resource_end_date_pulled_from_remote_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Resource {{ resource.name }} end date updated automatically.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        The end date of resource <a href="{{ resource_url }}">{{ resource.name }}</a>
        in project <strong>{{ resource.project.name }}</strong> has been updated automatically.
    </p>
    <ul>
        <li>Previous end date: {{ old_end_date }}</li>
        <li>New end date: {{ new_end_date }}</li>
    </ul>
    <p>
        <strong>Reason:</strong> The local end date was in the past and has been synced
        from the central allocation system.
    </p>
    {% if remote_events %}
    <p>Recent related events from the central system:</p>
    <ul>
        {% for event in remote_events %}
        <li>{{ event.message }}</li>
        {% endfor %}
    </ul>
    {% endif %}
    <p>
        Thank you!
    </p>
    </body>
    </html>

```

### marketplace_policy.notification_about_project_cost_exceeded_limit

Notification about a cost or usage policy whose limit is exceeded. The recipients are the project team, the organization owners or the external addresses, as the policy says.

#### Templates

=== "marketplace_policy/notification_about_project_cost_exceeded_limit_subject.txt"

```txt

    {{ scope_class }} {{ scope_name }} {{ metric|default:"cost" }} has exceeded the limit.

```

=== "marketplace_policy/notification_about_project_cost_exceeded_limit_message.txt"

```txt

    Hello!
    {{ scope_class }} {{ scope_name }} ({{ scope_url }}) {{ metric|default:"cost" }} has exceeded the limit{% if limit is not None %} of {{ limit }}{% endif %}.{% if is_total %} This is the total of all organizations the policy applies to.{% endif %}

```

=== "marketplace_policy/notification_about_project_cost_exceeded_limit_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>{{ scope_class }} {{ scope_name }} {{ metric|default:"cost" }} has exceeded the limit.</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        {{ scope_class }} <a href='{{ scope_url }}'>{{ scope_name }}</a> {{ metric|default:"cost" }} has exceeded the limit{% if limit is not None %} of {{ limit }}{% endif %}.{% if is_total %} This is the total of all organizations the policy applies to.{% endif %}
    </p>
    </body>
    </html>

```

### policy_notifications.slurm_resource_usage_threshold_exceeded

Notification about a resource whose usage reaches the notification threshold of a SLURM periodic usage policy. The recipients are the organization owners or the external addresses, as the policy says.

#### Templates

=== "policy_notifications/slurm_resource_usage_threshold_exceeded_subject.txt"

```txt

    {{ resource_name }} has used {{ usage_percentage|floatformat }}% of its allocation

```

=== "policy_notifications/slurm_resource_usage_threshold_exceeded_message.txt"

```txt

    Hello!

    The resource {{ resource_name }} in the project {{ project_name }} of {{ customer_name }} has used {{ usage_percentage|floatformat }}% of its allocation for the current period.

```

=== "policy_notifications/slurm_resource_usage_threshold_exceeded_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>{{ resource_name }} has used {{ usage_percentage|floatformat }}% of its allocation</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    <p>
        The resource <strong>{{ resource_name }}</strong> in the project {{ project_name }} of {{ customer_name }} has used {{ usage_percentage|floatformat }}% of its allocation for the current period.
    </p>
    </body>
    </html>

```

## WALDUR_MASTERMIND.SUPPORT

### support.description

A template used for generating the issue description field during issue creation.

#### Templates

=== "support/description.txt"

```txt

    {{issue.description}}

    Additional Info:
    {% if issue.customer %}- Organization: {{issue.customer.name}}
    {% endif %}{% if issue.project %}- Project: {{issue.project.name}}
    {% endif %}{% if order %}- Order: {{order.uuid.hex}} ({{order.get_type_display}})
    {% if order.resource %}- Resource: {{order.resource.name}} (UUID: {{order.resource.uuid.hex}})
    {% if order.resource.backend_id %}- Backend ID: {{order.resource.backend_id}}
    {% endif %}{% endif %}{% elif issue.resource %}{% if issue.resource.service_settings %}{% if issue.resource.service_settings.type %}- Service type: {{issue.resource.service_settings.type}}
    {% endif %}- Offering name: {{ issue.resource.service_settings.name }}
    - Offering provided by: {{ issue.resource.service_settings.customer.name }}
    {% endif %}- Affected resource: {{issue.resource}}
    - Backend ID: {{issue.resource.backend_id}}
    {% endif %}- Site name: {{ config.SITE_NAME }}
    - Site URL: {{ config.HOMEPORT_URL }}

```

### support.notification_comment_added

Notification about a new comment in the issue. The recipient is issue caller.

#### Templates

=== "support/notification_comment_added_subject.txt"

```txt

    Your support request has a new comment

```

=== "support/notification_comment_added_message.txt"

```txt

    Hello!

    {% if is_system_comment %}A new comment was added{% else %}{{ comment.author.name }} commented{% endif %} on your support request "{{ issue.summary }}":

    {{ description }}

    To reply, go to {{ issue_url }}.

```

=== "support/notification_comment_added_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Your support request ({{ issue.key }}) has a new comment</title>
    </head>
    <body>
    <p>
        {% if is_system_comment %}
            Added a new comment.
        {% else %}
            {{ comment.author.name }} added a new comment.
        {% endif %}
    </p>
    <p>
        <a href="{{ issue_url }}">[{{ issue.key }}] {{ issue.summary }}</a>
    </p>
    <div>
        {{ description|safe }}
    </div>
    </body>
    </html>

```

### support.notification_comment_added_staff

Notification to the assignee, or to all staff and support users when the ticket is unassigned, about a comment added by the issue caller or by another user who is not staff or support, such as an organization owner or a project admin. Sent only by the built-in service desk — the Atlassian, Zammad and SMAX backends notify their own agents.

#### Templates

=== "support/notification_comment_added_staff_subject.txt"

```txt

    [{{ issue.key }}] New comment from {{ comment.author.name|default:"the requester" }}: {{ issue.summary.strip }}

```

=== "support/notification_comment_added_staff_message.txt"

```txt

    {{ comment.author.name|default:"The requester" }} has commented on a support request.

    Request: {{ issue.key }}
    Summary: {{ issue.summary.strip }}
    Status: {{ issue.status }}
    {% if issue.assignee %}Assignee: {{ issue.assignee.name }}
    {% endif %}{% if issue.customer %}Organization: {{ issue.customer.name }}
    {% endif %}{% if issue.project %}Project: {{ issue.project.name }}
    {% endif %}
    Comment:
    {{ comment.description.strip }}

    Open the request: {{ issue_url }}

```

=== "support/notification_comment_added_staff_message.html"

```txt

    <p>{{ comment.author.name|default:"The requester" }} has commented on a support request.</p>
    <p><strong>Request:</strong> {{ issue.key }}<br>
    <strong>Summary:</strong> {{ issue.summary.strip }}<br>
    <strong>Status:</strong> {{ issue.status }}
    {% if issue.assignee %}<br><strong>Assignee:</strong> {{ issue.assignee.name }}{% endif %}
    {% if issue.customer %}<br><strong>Organization:</strong> {{ issue.customer.name }}{% endif %}
    {% if issue.project %}<br><strong>Project:</strong> {{ issue.project.name }}{% endif %}</p>
    <p><strong>Comment:</strong></p>
    <p>{{ comment.description.strip }}</p>
    <p><a href="{{ issue_url }}">Open the request</a></p>

```

### support.notification_comment_updated

Notification about an update in the issue comment. The recipient is issue caller.

#### Templates

=== "support/notification_comment_updated_subject.txt"

```txt

    The comment has been updated

```

=== "support/notification_comment_updated_message.txt"

```txt

    Hello!

    The comment has been updated. Please go to {{issue_url}} to see it.

```

=== "support/notification_comment_updated_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>The comment has been updated ({{ issue.key }})</title>
    </head>
    <body>
    <p>
        {{ comment.author.name }} updated comment.
    </p>
    <p>
        <a href="{{ issue_url }}">[{{ issue.key }}] {{ issue.summary }}</a>
    </p>
    <p>
        Old comment:
    </p>
    <p>
        {{ old_description|safe }}
    </p>
    <p>
        New comment:
    </p>
    <p>
        {{ description|safe }}
    </p>
    </body>
    </html>

```

### support.notification_comment_updated_staff

Notification to the assignee, or to all staff and support users when the ticket is unassigned, that the issue caller, or another user who is not staff or support, has edited one of their comments. Sent only by the built-in service desk.

#### Templates

=== "support/notification_comment_updated_staff_subject.txt"

```txt

    [{{ issue.key }}] Comment edited by {{ comment.author.name|default:"the requester" }}: {{ issue.summary.strip }}

```

=== "support/notification_comment_updated_staff_message.txt"

```txt

    {{ comment.author.name|default:"The requester" }} has edited a comment on a support request.

    Request: {{ issue.key }}
    Summary: {{ issue.summary.strip }}
    Status: {{ issue.status }}
    {% if issue.assignee %}Assignee: {{ issue.assignee.name }}
    {% endif %}{% if issue.customer %}Organization: {{ issue.customer.name }}
    {% endif %}{% if issue.project %}Project: {{ issue.project.name }}
    {% endif %}
    Previous comment:
    {{ old_description.strip }}

    Edited comment:
    {{ comment.description.strip }}

    Open the request: {{ issue_url }}

```

=== "support/notification_comment_updated_staff_message.html"

```txt

    <p>{{ comment.author.name|default:"The requester" }} has edited a comment on a support request.</p>
    <p><strong>Request:</strong> {{ issue.key }}<br>
    <strong>Summary:</strong> {{ issue.summary.strip }}<br>
    <strong>Status:</strong> {{ issue.status }}
    {% if issue.assignee %}<br><strong>Assignee:</strong> {{ issue.assignee.name }}{% endif %}
    {% if issue.customer %}<br><strong>Organization:</strong> {{ issue.customer.name }}{% endif %}
    {% if issue.project %}<br><strong>Project:</strong> {{ issue.project.name }}{% endif %}</p>
    <p><strong>Previous comment:</strong></p>
    <p>{{ old_description.strip }}</p>
    <p><strong>Edited comment:</strong></p>
    <p>{{ comment.description.strip }}</p>
    <p><a href="{{ issue_url }}">Open the request</a></p>

```

### support.notification_issue_created

Notification to staff and support users about a newly created support request. Sent only by the built-in service desk — the Atlassian, Zammad and SMAX backends notify their own agents.

#### Templates

=== "support/notification_issue_created_subject.txt"

```txt

    [{{ issue.key }}] New support request: {{ issue.summary.strip }}

```

=== "support/notification_issue_created_message.txt"

```txt

    A new support request has been created.

    Request: {{ issue.key }}
    Summary: {{ issue.summary.strip }}
    Type: {{ issue.type }}
    {% if issue.priority %}Priority: {{ issue.priority }}
    {% endif %}Reported by: {{ issue.caller.full_name|default:issue.caller.username|default:"unknown" }}
    {% if issue.customer %}Organization: {{ issue.customer.name }}
    {% endif %}{% if issue.project %}Project: {{ issue.project.name }}
    {% endif %}
    Description:
    {{ issue.description.strip }}

```

=== "support/notification_issue_created_message.html"

```txt

    <p>A new support request has been created.</p>
    <p><strong>Request:</strong> {{ issue.key }}<br>
    <strong>Summary:</strong> {{ issue.summary.strip }}<br>
    <strong>Type:</strong> {{ issue.type }}<br>
    {% if issue.priority %}<strong>Priority:</strong> {{ issue.priority }}<br>{% endif %}
    <strong>Reported by:</strong> {{ issue.caller.full_name|default:issue.caller.username|default:"unknown" }}
    {% if issue.customer %}<br><strong>Organization:</strong> {{ issue.customer.name }}{% endif %}
    {% if issue.project %}<br><strong>Project:</strong> {{ issue.project.name }}{% endif %}</p>
    <p><strong>Description:</strong></p>
    <p>{{ issue.description.strip }}</p>

```

### support.notification_issue_escalated

Notification to staff and support users that a support request has been escalated. Sent only by the built-in service desk.

#### Templates

=== "support/notification_issue_escalated_subject.txt"

```txt

    [{{ issue.key }}] Escalated: {{ issue.summary.strip }}

```

=== "support/notification_issue_escalated_message.txt"

```txt

    A support request has been escalated.

    Request: {{ issue.key }}
    Summary: {{ issue.summary.strip }}
    {% if issue.customer %}Organization: {{ issue.customer.name }}
    {% endif %}
    Reason for escalation:
    {{ reason }}

```

=== "support/notification_issue_escalated_message.html"

```txt

    <p>A support request has been escalated.</p>
    <p><strong>Request:</strong> {{ issue.key }}<br>
    <strong>Summary:</strong> {{ issue.summary.strip }}
    {% if issue.customer %}<br><strong>Organization:</strong> {{ issue.customer.name }}{% endif %}</p>
    <p><strong>Reason for escalation:</strong></p>
    <p>{{ reason }}</p>

```

### support.notification_issue_feedback

Notification about a feedback related to the issue. The recipient is issue caller.

#### Templates

=== "support/notification_issue_feedback_subject.txt"

```txt

    Please share your feedback: {{ issue.summary }}

```

=== "support/notification_issue_feedback_message.txt"

```txt

    Hello, {{issue.caller.full_name}}!

    We would like to hear your feedback regarding your recent experience with support for {{issue_url}}.

    Click on the evaluations below to provide the feedback.

    {% for link in feedback_links%}
        {{link.label}}: {{link.link}}
    {% endfor %}

```

=== "support/notification_issue_feedback_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>The issue you have ({{ issue.key }}) has been updated</title>

        <style>
            * {
              font-family: sans-serif;
            }
            .rating {
              unicode-bidi: bidi-override;
              direction: rtl;
              width: 500px;
            }
            .rating > a {
              display: inline-block;
              position: relative;
              width: 1.1em;
              text-decoration: none;
              font-size: xx-large;
              color: rgba(180, 179, 178, 1);
            }
            .rating > a:hover:before,
            .rating > a:hover ~ a:before {
               content: "\2605";
               position: absolute;
               color: rgba(224, 194, 75, 1);
            }
        </style>

    </head>
    <body>
    <p>Hello, {{issue.caller.full_name}}!</p>
    <p>We would like to hear your feedback regarding your recent experience with support for
        <a href='{{issue_url}}'>{{ issue.summary }}</a>.
    </p>
    <p>Click the stars below to provide your feedback:</p>
    <div class="rating">
        {% for link in feedback_links reversed %}
            <a href='{{link.link}}'>☆</a>
        {% endfor %}
    </div>
    </body>
    </html>

```

### support.notification_issue_updated

Notification about an update in the issue. The recipient is issue caller.

#### Templates

=== "support/notification_issue_updated_subject.txt"

```txt

    Updated issue: {{ issue.summary }}

```

=== "support/notification_issue_updated_message.txt"

```txt

    Hello!

    The issue you have has been updated.

    {% if changed.status %}
    Status has been changed from {{ changed.status }} to {{ issue.status }}.
    {% endif %}
    {% if changed.description %}
    Description has been changed from {{ changed.description }} to {{ issue.description }}.
    {% endif %}
    {% if changed.summary %}
    Summary has been changed from {{ changed.summary }} to {{ issue.summary }}.
    {% endif %}
    {% if changed.priority %}
    Priority has been changed from {{ changed.priority }} to {{ issue.priority }}.
    {% endif %}

    Please go to {{issue_url}} to see it.

```

=== "support/notification_issue_updated_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>The issue you have ({{ issue.key }}) has been updated</title>
    </head>
    <body>
    <p>
        Hello!
    </p>
    {% if changed.status %}
    <p>
        Status has been changed from <strong>{{ changed.status }}</strong> to <strong>{{ issue.status }}</strong>.
    </p>
    {% endif %}
    {% if old_description %}
    <p>
        Description has been changed from <strong>{{ old_description|safe }}</strong> to <strong>{{ description|safe }}</strong>.
    </p>
    {% endif %}
    {% if changed.summary %}
    <p>
        Summary has been changed from <strong>{{ changed.summary }}</strong> to <strong>{{ issue.summary }}</strong>.
    </p>
    {% endif %}
    {% if changed.priority %}
    <p>
        Priority has been changed from <strong>{{ changed.priority }}</strong> to <strong>{{ issue.priority }}</strong>.
    </p>
    {% endif %}
    <p>
        Please visit <a href="{{ issue_url }}">{{ site_name }}</a> to find out more details.
    </p>
    </body>
    </html>

```

### support.provider_customer_comment

Notify a provider helpdesk that the customer commented on a ticket routed to them.

#### Templates

=== "support/provider_customer_comment_subject.txt"

```txt

    [{{ issue.key }}] Customer comment: {{ issue.summary }}

```

=== "support/provider_customer_comment_message.txt"

```txt

    A customer has added a comment to ticket {{ issue.key }}.

    Comment:
    {{ comment.description }}

```

=== "support/provider_customer_comment_message.html"

```txt

    <p>A customer has added a comment to ticket <strong>{{ issue.key }}</strong>.</p>
    <p><strong>Comment:</strong></p>
    <p>{{ comment.description }}</p>

```

### support.provider_email_comment

Email a provider a customer comment via the email support backend.

#### Templates

=== "support/provider_email_comment_subject.txt"

```txt

    [{{ issue.key }}] New comment on ticket: {{ issue.summary }}

```

=== "support/provider_email_comment_message.txt"

```txt

    A new comment has been added to ticket {{ issue.key }}.

    Comment by {{ comment.author.name }}:
    {{ comment.description }}

```

=== "support/provider_email_comment_message.html"

```txt

    <p>A new comment has been added to ticket <strong>{{ issue.key }}</strong>.</p>
    <p><strong>Comment by {{ comment.author.name }}:</strong></p>
    <p>{{ comment.description }}</p>

```

### support.provider_email_new_ticket

Email a provider a new ticket via the email support backend.

#### Templates

=== "support/provider_email_new_ticket_subject.txt"

```txt

    [{{ issue.key }}] New support ticket: {{ issue.summary }}

```

=== "support/provider_email_new_ticket_message.txt"

```txt

    A new support ticket has been routed to your helpdesk.

    Ticket: {{ issue.key }}
    Summary: {{ issue.summary }}
    Type: {{ issue.type }}
    Priority: {{ issue.priority }}

    Description:
    {{ issue.description }}

```

=== "support/provider_email_new_ticket_message.html"

```txt

    <p>A new support ticket has been routed to your helpdesk.</p>
    <p><strong>Ticket:</strong> {{ issue.key }}<br>
    <strong>Summary:</strong> {{ issue.summary }}<br>
    <strong>Type:</strong> {{ issue.type }}<br>
    <strong>Priority:</strong> {{ issue.priority }}</p>
    <p><strong>Description:</strong></p>
    <p>{{ issue.description }}</p>

```

### support.provider_escalation

Notify a provider helpdesk that a routed ticket has been escalated.

#### Templates

=== "support/provider_escalation_subject.txt"

```txt

    [{{ child_issue.key }}] ESCALATED: {{ issue.summary }}

```

=== "support/provider_escalation_message.txt"

```txt

    Ticket {{ issue.key }} has been escalated.

    Reason: {{ reason }}

    Summary: {{ issue.summary }}
    Priority: {{ issue.priority }}

```

=== "support/provider_escalation_message.html"

```txt

    <p>Ticket <strong>{{ issue.key }}</strong> has been escalated.</p>
    <p><strong>Reason:</strong> {{ reason }}</p>
    <p><strong>Summary:</strong> {{ issue.summary }}<br>
    <strong>Priority:</strong> {{ issue.priority }}</p>

```

### support.provider_new_ticket

Notify a provider helpdesk about a new ticket routed to them.

#### Templates

=== "support/provider_new_ticket_subject.txt"

```txt

    [{{ issue.key }}] New ticket: {{ issue.summary }}

```

=== "support/provider_new_ticket_message.txt"

```txt

    A new support ticket has been assigned to your helpdesk.

    Ticket: {{ issue.key }}
    Summary: {{ issue.summary }}
    Type: {{ issue.type }}
    Priority: {{ issue.priority }}

    Description:
    {{ issue.description }}

```

=== "support/provider_new_ticket_message.html"

```txt

    <p>A new support ticket has been assigned to your helpdesk.</p>
    <p><strong>Ticket:</strong> {{ issue.key }}<br>
    <strong>Summary:</strong> {{ issue.summary }}<br>
    <strong>Type:</strong> {{ issue.type }}<br>
    <strong>Priority:</strong> {{ issue.priority }}</p>
    <p><strong>Description:</strong></p>
    <p>{{ issue.description }}</p>

```

### support.provider_sla_warning

Notify a provider helpdesk that a routed ticket is approaching its SLA deadline.

#### Templates

=== "support/provider_sla_warning_subject.txt"

```txt

    [{{ issue.key }}] SLA Warning: {{ issue.summary }}

```

=== "support/provider_sla_warning_message.txt"

```txt

    Ticket {{ issue.key }} is approaching its SLA deadline.

    Summary: {{ issue.summary }}
    Priority: {{ issue.priority }}

    Please take action to avoid an SLA breach.

```

=== "support/provider_sla_warning_message.html"

```txt

    <p>Ticket <strong>{{ issue.key }}</strong> is approaching its SLA deadline.</p>
    <p><strong>Summary:</strong> {{ issue.summary }}<br>
    <strong>Priority:</strong> {{ issue.priority }}</p>
    <p>Please take action to avoid an SLA breach.</p>

```

### support.provider_ticket_withdrawn

Notify a provider helpdesk that a ticket previously routed to them was rerouted away.

#### Templates

=== "support/provider_ticket_withdrawn_subject.txt"

```txt

    [{{ child_key|default:issue.key }}] Ticket withdrawn: {{ issue.summary }}

```

=== "support/provider_ticket_withdrawn_message.txt"

```txt

    A support ticket previously routed to your helpdesk has been withdrawn and reassigned to a different provider.

    Ticket: {{ child_key|default:issue.key }}
    Summary: {{ issue.summary }}

    No further action is required on your side. If you have already opened a corresponding ticket in your system, you may close it.

```

=== "support/provider_ticket_withdrawn_message.html"

```txt

    <p>A support ticket previously routed to your helpdesk has been withdrawn and reassigned to a different provider.</p>
    <p><strong>Ticket:</strong> {{ child_key|default:issue.key }}<br>
    <strong>Summary:</strong> {{ issue.summary }}</p>
    <p>No further action is required on your side. If you have already opened a corresponding ticket in your system, you may close it.</p>

```

### support.summary

A template used for generating the issue summary field during issue creation.

#### Templates

=== "support/summary.txt"

```txt

    {% if issue.customer.abbreviation %}{{issue.customer.abbreviation}}: {% endif %}{{issue.summary}}

```

## WALDUR_MASTERMIND.PROPOSAL

### proposal.assignment_batch_expired

Notifies call managers that a reviewer's assignment batch expired before they responded to every proposal.

#### Templates

=== "proposal/assignment_batch_expired_subject.txt"

```txt

    Review assignments for "{{ call_name }}" expired without a response from {{ reviewer_name }}

```

=== "proposal/assignment_batch_expired_message.txt"

```txt

    Hello,

    The review assignments sent to {{ reviewer_name }} for the call "{{ call_name }}" on {{ sent_at|datetime_tz }} expired on {{ expired_at|datetime_tz }} before every proposal was accepted or declined ({{ items_count }} proposal{{ items_count|pluralize }} in the batch).

    You can extend the deadline or reassign the proposals here:

    {{ assignments_url }}

    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "proposal/assignment_batch_expired_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
    <p>Hello,</p>

    <p>The review assignments sent to <strong>{{ reviewer_name }}</strong> for the call "<strong>{{ call_name }}</strong>" on {{ sent_at|datetime_tz }} expired on {{ expired_at|datetime_tz }} before every proposal was accepted or declined ({{ items_count }} proposal{{ items_count|pluralize }} in the batch).</p>

    <p>You can extend the deadline or reassign the proposals here:</p>

    <p><a href="{{ assignments_url }}">{{ assignments_url }}</a></p>

    <p><em>This is an automated message from {{ site_name }}. Please do not reply to this email.</em></p>
    </body>
    </html>

```

### proposal.assignment_expiry_reminder

Reminds a reviewer that their assignment batch expires soon; the lead time is set per call.

#### Templates

=== "proposal/assignment_expiry_reminder_subject.txt"

```txt

    Reminder: your review assignments for "{{ call_name }}" expire soon

```

=== "proposal/assignment_expiry_reminder_message.txt"

```txt

    Dear {{ reviewer_name }},

    You have been asked to review {{ items_count }} proposal{{ items_count|pluralize }} in the call "{{ call_name }}" on {{ site_name }}, and the invitation expires soon.

    Please accept or decline each proposal before {{ expires_at|datetime_tz }}:

    {{ link }}

    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "proposal/assignment_expiry_reminder_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
    <p>Dear {{ reviewer_name }},</p>

    <p>You have been asked to review {{ items_count }} proposal{{ items_count|pluralize }} in the call "<strong>{{ call_name }}</strong>" on {{ site_name }}, and the invitation expires soon.</p>

    <p>Please accept or decline each proposal before <strong>{{ expires_at|datetime_tz }}</strong>:</p>

    <p><a href="{{ link }}">{{ link }}</a></p>

    <p><em>This is an automated message from {{ site_name }}. Please do not reply to this email.</em></p>
    </body>
    </html>

```

### proposal.award_conditions

Tells the applicant and an awarded offering's contact, together, the conditions the offering was accepted under, once the award is decided and may be known. One mail per offering accepted conditionally; the call's contact is copied.

#### Templates

=== "proposal/award_conditions_subject.txt"

```txt

    {{ proposal_name }}: conditions of the award on {{ offering_name }}

```

=== "proposal/award_conditions_message.txt"

```txt

    Dear {{ proposal_creator_name }},

    Your proposal "{{ proposal_name }}"{% if call_name %} to "{{ call_name }}"{% endif %} was awarded resources on "{{ offering_name }}"{% if provider_name %} of {{ provider_name }}{% endif %} under these conditions:

    {{ conditions }}

    Please settle them with {% if provider_name %}{{ provider_name }}{% else %}the provider{% endif %}{% if contact_emails %}, reached at {{ contact_emails|join:", " }}{% endif %}.{% if contact_emails %} Replying to all recipients of this message reaches them too.{% endif %}

    The proposal:
    {{ proposal_url }}

    This is an automated message from {{ site_name }}.

```

=== "proposal/award_conditions_message.html"

```txt

    <html>
    <body>
        <p>Dear {{ proposal_creator_name }},</p>
        <p>Your proposal "<strong>{{ proposal_name }}</strong>"{% if call_name %} to "<strong>{{ call_name }}</strong>"{% endif %} was awarded resources on "<strong>{{ offering_name }}</strong>"{% if provider_name %} of {{ provider_name }}{% endif %} under these conditions:</p>
        <blockquote>{{ conditions|linebreaks }}</blockquote>
        <p>Please settle them with {% if provider_name %}{{ provider_name }}{% else %}the provider{% endif %}{% if contact_emails %}, reached at {{ contact_emails|join:", " }}{% endif %}.{% if contact_emails %} Replying to all recipients of this message reaches them too.{% endif %}</p>
        <p>The proposal: <a href="{{ proposal_url }}">{{ proposal_url }}</a></p>
        <p><em>This is an automated message from {{ site_name }}.</em></p>
    </body>
    </html>

```

### proposal.award_items_declined

Tells a call's managers and an offering's managers that the applicant accepted the award but declined what it grants on the offering, which is therefore not provisioned.

#### Templates

=== "proposal/award_items_declined_subject.txt"

```txt

    {{ proposal_name }}: the applicant declined the award on {{ offering_name }}

```

=== "proposal/award_items_declined_message.txt"

```txt

    Hello,

    The applicant of proposal "{{ proposal_name }}" of call "{{ call_name }}" accepted the award but declined {% if item_count == 1 %}the item{% else %}the {{ item_count }} items{% endif %} awarded on "{{ offering_name }}". Nothing is provisioned on that offering for this proposal; the rest of the award is.

    The proposal:
    {{ proposal_url }}

    This is an automated message from {{ site_name }}.

```

=== "proposal/award_items_declined_message.html"

```txt

    <html>
    <body>
        <p>Hello,</p>
        <p>The applicant of proposal "<strong>{{ proposal_name }}</strong>" of call "<strong>{{ call_name }}</strong>" accepted the award but declined {% if item_count == 1 %}the item{% else %}the {{ item_count }} items{% endif %} awarded on "<strong>{{ offering_name }}</strong>". Nothing is provisioned on that offering for this proposal; the rest of the award is.</p>
        <p>The proposal: <a href="{{ proposal_url }}">{{ proposal_url }}</a></p>
        <p><em>This is an automated message from {{ site_name }}.</em></p>
    </body>
    </html>

```

### proposal.award_provision_failed

Tells a call's managers that allocation could not order an awarded item, and why.

#### Templates

=== "proposal/award_provision_failed_subject.txt"

```txt

    {{ proposal_name }}: an awarded item could not be ordered

```

=== "proposal/award_provision_failed_message.txt"

```txt

    Dear call manager,

    Allocation could not order the item on "{{ offering_name }}" awarded to proposal "{{ proposal_name }}" of call "{{ call_name }}":

    {{ error }}

    Once the provider has fixed it, order the item again from the proposal's award:
    {{ proposal_url }}

    This is an automated message from {{ site_name }}.

```

=== "proposal/award_provision_failed_message.html"

```txt

    <html>
    <body>
        <p>Dear call manager,</p>
        <p>Allocation could not order the item on "<strong>{{ offering_name }}</strong>" awarded to proposal "<strong>{{ proposal_name }}</strong>" of call "<strong>{{ call_name }}</strong>":</p>
        <p>{{ error }}</p>
        <p>Once the provider has fixed it, order the item again from the proposal's award: <a href="{{ proposal_url }}">{{ proposal_url }}</a></p>
        <p><em>This is an automated message from {{ site_name }}.</em></p>
    </body>
    </html>

```

### proposal.call_offering_terms_changed

Tells the managers of an offering a call took in that the call's limits or pools on it changed after they accepted.

#### Templates

=== "proposal/call_offering_terms_changed_subject.txt"

```txt

    {{ call_name }} changed its terms for {{ offering_name }}

```

=== "proposal/call_offering_terms_changed_message.txt"

```txt

    Hello,

    {{ changed_by }} changed what call "{{ call_name }}" asks of your offering "{{ offering_name }}", which you accepted into the call. The terms now:
    {% for rule in rules %}
    - {{ rule.component_type }}: {% if rule.min_per_proposal is not None %}at least {{ rule.min_per_proposal }}{% endif %}{% if rule.max_per_proposal is not None %} at most {{ rule.max_per_proposal }}{% endif %}{% if rule.default_amount is not None %}, {{ rule.default_amount }} by default{% endif %} per proposal
    {% endfor %}{% for pool in pools %}
    - {{ pool.component_type }}: {{ pool.offered_total }} in all{% if pool.round_name %} in round {{ pool.round_name }}{% endif %}
    {% endfor %}
    If the call now asks more than your offering can give, contact the call's managers.

    Your calls: {{ calls_url }}

    This is an automated message from {{ site_name }}.

```

=== "proposal/call_offering_terms_changed_message.html"

```txt

    <html>
    <body>
        <p>Hello,</p>
        <p>{{ changed_by }} changed what call "<strong>{{ call_name }}</strong>" asks of your offering "<strong>{{ offering_name }}</strong>", which you accepted into the call. The terms now:</p>
        <ul>
        {% for rule in rules %}<li>{{ rule.component_type }}: {% if rule.min_per_proposal is not None %}at least {{ rule.min_per_proposal }}{% endif %}{% if rule.max_per_proposal is not None %} at most {{ rule.max_per_proposal }}{% endif %}{% if rule.default_amount is not None %}, {{ rule.default_amount }} by default{% endif %} per proposal</li>{% endfor %}
        {% for pool in pools %}<li>{{ pool.component_type }}: {{ pool.offered_total }} in all{% if pool.round_name %} in round {{ pool.round_name }}{% endif %}</li>{% endfor %}
        </ul>
        <p>If the call now asks more than your offering can give, contact the call's managers.</p>
        <p><a href="{{ calls_url }}">Your calls</a></p>
        <p><em>This is an automated message from {{ site_name }}.</em></p>
    </body>
    </html>

```

### proposal.conflict_reported

Notifies call managers that the holder of an evaluator role, or a reviewer offered an assignment, reported a conflict of interest with a proposal.

#### Templates

=== "proposal/conflict_reported_subject.txt"

```txt

    Conflict of interest reported: {{ proposal_name }}

```

=== "proposal/conflict_reported_message.txt"

```txt

    Dear call manager,

    {{ reported_by }}, {% if is_review_assignment %}asked to review{% else %}{{ role_name }} of{% endif %} the proposal "{{ proposal_name }}" in the call "{{ call_name }}", round "{{ round_name }}", reported a conflict of interest with it ({{ coi_type }}):

    {{ description }}

    {% if is_review_assignment %}Their assignment is blocked while the conflict stands. Recuse them to keep it closed, or dismiss or waive the conflict to give it back.{% else %}Their role gives them no access to the proposal while the conflict stands. Recuse them to take the role away, or dismiss or waive the conflict to give it back.{% endif %}

    You can view the proposal here:
    {{ proposal_url }}

    This is an automated message from the {{ site_name }}. Please do not reply to this email.

```

=== "proposal/conflict_reported_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
        <p>Dear call manager,</p>
        <p>
            {{ reported_by }}, {% if is_review_assignment %}asked to review{% else %}{{ role_name }} of{% endif %} the proposal "{{ proposal_name }}" in the call "{{ call_name }}", round "{{ round_name }}", reported a conflict of interest with it ({{ coi_type }}):
        </p>
        <blockquote>{{ description|linebreaksbr }}</blockquote>
        <p>
            {% if is_review_assignment %}Their assignment is blocked while the conflict stands. Recuse them to keep it closed, or dismiss or waive the conflict to give it back.{% else %}Their role gives them no access to the proposal while the conflict stands. Recuse them to take the role away, or dismiss or waive the conflict to give it back.{% endif %}
        </p>
        <p>
            You can view the proposal here:<br>
            <a href="{{ proposal_url }}">{{ proposal_url }}</a>
        </p>
        <p>
            This is an automated message from the {{ site_name }}. Please do not reply to this email.
        </p>
    </body>
    </html>

```

### proposal.contribution_delegated

Tells an evaluator or provider that a contribution slot of a workflow step -- a technical assessment, a report -- was handed to them or taken back, or that the person they handed it to accepted or declined it.

#### Templates

=== "proposal/contribution_delegated_subject.txt"

```txt

    {% if event == "delegated" %}{{ step_name }} of proposal {{ proposal_name }} is handed to you{% elif event == "accepted" %}{{ actor_name }} accepted {{ step_name }} of proposal {{ proposal_name }}{% elif event == "declined" %}{{ actor_name }} declined {{ step_name }} of proposal {{ proposal_name }}{% else %}{{ step_name }} of proposal {{ proposal_name }} is no longer yours{% endif %}

```

=== "proposal/contribution_delegated_message.txt"

```txt

    Dear {{ recipient_name }},
    {% if event == "delegated" %}
    {{ actor_name }} handed you "{{ step_name }}"{% if offering_name %} for {{ offering_name }}{% endif %} on the proposal "{{ proposal_name }}" in call "{{ call_name }}".{% if due_at %} It is due on {{ due_at|datetime_tz }}.{% endif %}

    Open the proposal to accept or decline it:
    {% elif event == "accepted" %}
    {{ actor_name }} accepted "{{ step_name }}"{% if offering_name %} for {{ offering_name }}{% endif %} on the proposal "{{ proposal_name }}" in call "{{ call_name }}" that you handed to them.

    Open the proposal:
    {% elif event == "declined" %}
    {{ actor_name }} declined "{{ step_name }}"{% if offering_name %} for {{ offering_name }}{% endif %} on the proposal "{{ proposal_name }}" in call "{{ call_name }}" that you handed to them. It is yours again: write it, or hand it to someone else.

    Open the proposal:
    {% else %}
    {{ actor_name }} took back "{{ step_name }}"{% if offering_name %} for {{ offering_name }}{% endif %} on the proposal "{{ proposal_name }}" in call "{{ call_name }}"; it is no longer yours to write.

    The proposal:
    {% endif %}
    {{ proposal_url }}

    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "proposal/contribution_delegated_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
    <p>Dear {{ recipient_name }},</p>
    {% if event == "delegated" %}
    <p>{{ actor_name }} handed you "<strong>{{ step_name }}</strong>"{% if offering_name %} for <strong>{{ offering_name }}</strong>{% endif %} on the proposal "<strong>{{ proposal_name }}</strong>" in call "<strong>{{ call_name }}</strong>".{% if due_at %} It is due on {{ due_at|datetime_tz }}.{% endif %}</p>
    <p>Open the proposal to accept or decline it:</p>
    {% elif event == "accepted" %}
    <p>{{ actor_name }} accepted "<strong>{{ step_name }}</strong>"{% if offering_name %} for <strong>{{ offering_name }}</strong>{% endif %} on the proposal "<strong>{{ proposal_name }}</strong>" in call "<strong>{{ call_name }}</strong>" that you handed to them.</p>
    <p>Open the proposal:</p>
    {% elif event == "declined" %}
    <p>{{ actor_name }} declined "<strong>{{ step_name }}</strong>"{% if offering_name %} for <strong>{{ offering_name }}</strong>{% endif %} on the proposal "<strong>{{ proposal_name }}</strong>" in call "<strong>{{ call_name }}</strong>" that you handed to them. It is yours again: write it, or hand it to someone else.</p>
    <p>Open the proposal:</p>
    {% else %}
    <p>{{ actor_name }} took back "<strong>{{ step_name }}</strong>"{% if offering_name %} for <strong>{{ offering_name }}</strong>{% endif %} on the proposal "<strong>{{ proposal_name }}</strong>" in call "<strong>{{ call_name }}</strong>"; it is no longer yours to write.</p>
    <p>The proposal:</p>
    {% endif %}
    <a href="{{ proposal_url }}">{{ proposal_url }}</a>

    <p><em>This is an automated message from {{ site_name }}. Please do not reply to this email.</em></p>
    </body>
    </html>

```

### proposal.expert_assignments_activated

Tells an expert named on a call ahead of their contract that it is signed by both parties, and what they may now work on.

#### Templates

=== "proposal/expert_assignments_activated_subject.txt"

```txt

    Your expert contract for call {{ call_name }} is signed

```

=== "proposal/expert_assignments_activated_message.txt"

```txt

    Dear {{ expert_name }},

    Your expert contract for {% if round_name %}the round "{{ round_name }}" of {% endif %}call "{{ call_name }}" is now signed by both parties. What you were named for is open to you:
    {% for assignment in assignments %}
    - {{ assignment }}{% endfor %}

    Open the call:

    {{ call_url }}

    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "proposal/expert_assignments_activated_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
    <p>Dear {{ expert_name }},</p>

    <p>Your expert contract for {% if round_name %}the round "<strong>{{ round_name }}</strong>" of {% endif %}call "<strong>{{ call_name }}</strong>" is now signed by both parties. What you were named for is open to you:</p>
    <ul>
    {% for assignment in assignments %}<li>{{ assignment }}</li>
    {% endfor %}</ul>
    <p>Open the call:</p>

    <a href="{{ call_url }}">{{ call_url }}</a>

    <p><em>This is an automated message from {{ site_name }}. Please do not reply to this email.</em></p>
    </body>
    </html>

```

### proposal.new_proposal_submitted

Notifies call managers about a new proposal submission.

#### Templates

=== "proposal/new_proposal_submitted_subject.txt"

```txt

    New proposal submitted: {{ proposal_name }}

```

=== "proposal/new_proposal_submitted_message.txt"

```txt

    Dear call manager,

    A new proposal has been submitted to the call "{{ call_name }}".

    Proposal details:
    - Name: {{ proposal_name }}
    - Submitted by: {{ proposal_creator_name }}
    - Submission date: {{ submission_date|datetime_tz }}
    - Round: {{ round_name }}

    You can review this proposal by visiting the following URL:
    {{ proposal_url }}

    This is an automated message from the {{ site_name }}. Please do not reply to this email.

```

=== "proposal/new_proposal_submitted_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
        <p>Dear call manager,</p>

        <p>A new proposal has been submitted to the call "{{ call_name }}".</p>

        <p>
            <strong>Proposal details:</strong><br>
            - Name: {{ proposal_name }}<br>
            - Submitted by: {{ proposal_creator_name }}<br>
            - Submission date: {{ submission_date|datetime_tz }}<br>
            - Round: {{ round_name }}
        </p>

        <p>
            You can review this proposal by visiting the following URL:<br>
            <a href="{{ proposal_url }}">{{ proposal_url }}</a>
        </p>

        <p>
            This is an automated message from the {{ site_name }}. Please do not reply to this email.
        </p>
    </body>
    </html>

```

### proposal.new_review_submitted

A notification to the call manager about a new review submission.

#### Templates

=== "proposal/new_review_submitted_subject.txt"

```txt

    Review submitted for proposal: {{ proposal_name }}

```

=== "proposal/new_review_submitted_message.txt"

```txt

    Dear call manager,

    A review has been submitted for proposal "{{ proposal_name }}" in call "{{ call_name }}".

    Review summary:
    - Reviewer: {{ reviewer_name }}
    - Submission date: {{ submission_date|datetime_tz }}
    - Score: {% if score is not None %}{{ score }}/{{ max_score }}{% else %}not rated{% endif %}
    {% if criteria %}
    Scores per criterion:
    {% for c in criteria %}- {{ c.name }}: {% if c.score is not None %}{{ c.score }}/{{ criterion_max_score }}{% else %}not rated{% endif %}
    {% endfor %}{% endif %}
    Review Progress:
    - Submitted reviews: {{ submitted_reviews }}
    - Pending reviews: {{ pending_reviews }}
    - Rejected reviews: {{ rejected_reviews }}

    You can view the full review details at:
    {{ review_url }}

    This is an automated message from the {{ site_name }}. Please do not reply to this email.

```

=== "proposal/new_review_submitted_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
        <title>Review Submitted</title>
    </head>
    <body>
        <p>Dear call manager,</p>

        <p>A review has been submitted for proposal "{{ proposal_name }}" in call "{{ call_name }}".</p>

        <p>
            <strong>Review summary:</strong><br>
            - Reviewer: {{ reviewer_name }}<br>
            - Submission date: {{ submission_date|datetime_tz }}<br>
            - Score: {% if score is not None %}{{ score }}/{{ max_score }}{% else %}not rated{% endif %}
        </p>
        {% if criteria %}
        <p>
            <strong>Scores per criterion:</strong><br>
            {% for c in criteria %}- {{ c.name }}: {% if c.score is not None %}{{ c.score }}/{{ criterion_max_score }}{% else %}not rated{% endif %}<br>
            {% endfor %}
        </p>
        {% endif %}

        <p>
            <strong>Review Progress:</strong><br>
            - Submitted reviews: {{ submitted_reviews }}<br>
            - Pending reviews: {{ pending_reviews }}<br>
            - Rejected reviews: {{ rejected_reviews }}<br>
        </p>

        <p>
            You can view the full review details at:<br>
            <a href="{{ review_url }}">{{ review_url }}</a>
        </p>

        <p>
            This is an automated message from the {{ site_name }}. Please do not reply to this email.
        </p>
    </body>
    </html>

```

### proposal.offering_round_opened

Tells the managers of an offering a call takes in that one of the call's rounds has opened.

#### Templates

=== "proposal/offering_round_opened_subject.txt"

```txt

    {{ call_name }}: a round opened, with {{ offering_name }}

```

=== "proposal/offering_round_opened_message.txt"

```txt

    Hello,

    Round "{{ round_name }}" of call "{{ call_name }}" has opened. The call takes in your offering "{{ offering_name }}", and closes for submissions on {{ cutoff|datetime_tz }}.
    {% if team_steps %}
    Your offering's team acts in these steps of the call: {{ team_steps }}. You will be asked once proposals reach them.
    {% endif %}
    Your calls: {{ calls_url }}

    This is an automated message from {{ site_name }}.

```

=== "proposal/offering_round_opened_message.html"

```txt

    <html>
    <body>
        <p>Hello,</p>
        <p>Round "<strong>{{ round_name }}</strong>" of call "<strong>{{ call_name }}</strong>" has opened. The call takes in your offering "<strong>{{ offering_name }}</strong>", and closes for submissions on {{ cutoff|datetime_tz }}.</p>
        {% if team_steps %}<p>Your offering's team acts in these steps of the call: {{ team_steps }}. You will be asked once proposals reach them.</p>{% endif %}
        <p><a href="{{ calls_url }}">Your calls</a></p>
        <p><em>This is an automated message from {{ site_name }}.</em></p>
    </body>
    </html>

```

### proposal.offering_team_digest

A daily digest to offering managers and those slots are handed to: their teams' open work on proposals, sent when slots opened or fell overdue.

#### Templates

=== "proposal/offering_team_digest_subject.txt"

```txt

    Your offering teams' open work{% if new_count %}: {{ new_count }} new{% endif %}{% if overdue_count %}, {{ overdue_count }} overdue{% endif %}

```

=== "proposal/offering_team_digest_message.txt"

```txt

    Hello {{ recipient_name }},

    Open work of your offering teams on calls for proposals:
    {% for slot in slots %}
    - {{ slot.offering_name }} / {{ slot.call_name }}: {{ slot.step_name }} of "{{ slot.proposal_name }}" -- {{ slot.holder }}{% if slot.due_at %}, due {{ slot.due_at|datetime_tz }}{% endif %}{% if slot.overdue %} (overdue){% endif %}
      {{ slot.proposal_url }}
    {% endfor %}
    Your calls: {{ calls_url }}

    This is an automated message from {{ site_name }}.

```

=== "proposal/offering_team_digest_message.html"

```txt

    <html>
    <body>
        <p>Hello {{ recipient_name }},</p>
        <p>Open work of your offering teams on calls for proposals:</p>
        <ul>
        {% for slot in slots %}
            <li>{{ slot.offering_name }} / {{ slot.call_name }}: {{ slot.step_name }} of "<a href="{{ slot.proposal_url }}">{{ slot.proposal_name }}</a>" &mdash; {{ slot.holder }}{% if slot.due_at %}, due {{ slot.due_at|datetime_tz }}{% endif %}{% if slot.overdue %} <strong>(overdue)</strong>{% endif %}</li>
        {% endfor %}
        </ul>
        <p><a href="{{ calls_url }}">Your calls</a></p>
        <p><em>This is an automated message from {{ site_name }}.</em></p>
    </body>
    </html>

```

### proposal.proposal_cancelled

A notification to proposal creator about the proposal cancellation.

#### Templates

=== "proposal/proposal_cancelled_subject.txt"

```txt

    Proposal canceled: {{ proposal_name }}

```

=== "proposal/proposal_cancelled_message.txt"

```txt

    Dear {{ proposal_creator_name }},

    Your proposal "{{ proposal_name }}" in call "{{ call_name }}" has been canceled.

    Cancellation details:
    - Proposal: {{ proposal_name }}
    - Cancellation date: {{ cancellation_date|datetime_tz }}
    - Reason for cancellation: Round closure/The submission deadline has passed and the proposal was not finalized

    All draft proposals are automatically canceled when a round closes. This ensures that only fully submitted proposals proceed to the review stage.

    You can still view your proposal by visiting:
    {{ proposal_url }}

    If you would like to resubmit your proposal, please check for upcoming rounds in this call or other relevant calls.

    This is an automated message from the {{ site_name }}. Please do not reply to this email.

```

=== "proposal/proposal_cancelled_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
        <title>Proposal Canceled</title>
    </head>
    <body>
        <p>Dear {{ proposal_creator_name }},</p>

        <p>Your proposal "{{ proposal_name }}" in call "{{ call_name }}" has been canceled.</p>

        <p>
            <strong>Cancellation details:</strong><br>
            - Proposal: {{ proposal_name }}<br>
            - Cancelation date: {{ cancellation_date|datetime_tz }}<br>
            - Reason for cancellation: Round closure/The submission deadline has passed and the proposal was not finalized
        </p>

        <p>All draft proposals are automatically canceled when a round closes. This ensures that only fully submitted proposals proceed to the review stage.</p>

        <p>
            You can still view your proposal by visiting:<br>
            <a href="{{ proposal_url }}">{{ proposal_url }}</a>
        </p>

        <p>If you would like to resubmit your proposal, please check for upcoming rounds in this call or other relevant calls.</p>

        <p>
            This is an automated message from the {{ site_name }}. Please do not reply to this email.
        </p>
    </body>
    </html>

```

=== "proposal/access_request_cancelled_subject.txt"

```txt

    Access request canceled: {{ proposal_name }}

```

=== "proposal/access_request_cancelled_message.txt"

```txt

    Dear {{ proposal_creator_name }},

    Your access request "{{ proposal_name }}" has been canceled: it was still a draft when its submission period ended ({{ cancellation_date|datetime_tz }}).

    A request is reviewed only once it has been submitted. You can still view it here:
    {{ proposal_url }}

    To ask for the service again, request it from its offering page.

    This is an automated message from the {{ site_name }}. Please do not reply to this email.

```

=== "proposal/access_request_cancelled_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
        <p>Dear {{ proposal_creator_name }},</p>
        <p>Your access request "{{ proposal_name }}" has been canceled: it was still a draft when its submission period ended ({{ cancellation_date|datetime_tz }}).</p>
        <p>A request is reviewed only once it has been submitted. You can still view it here:<br>
            <a href="{{ proposal_url }}">{{ proposal_url }}</a></p>
        <p>To ask for the service again, request it from its offering page.</p>
        <p>This is an automated message from the {{ site_name }}. Please do not reply to this email.</p>
    </body>
    </html>

```

### proposal.proposal_decision_for_reviewer

A notification to the reviewer about the proposal decision (approved/rejected) which they reviewed.

#### Templates

=== "proposal/proposal_decision_for_reviewer_subject.txt"

```txt

    Decision made: Proposal {{ proposal_state }} - {{ proposal_name }}

```

=== "proposal/proposal_decision_for_reviewer_message.txt"

```txt

    Dear {{ reviewer_name }},

    A decision has been made on the proposal "{{ proposal_name }}" in call "{{ call_name }}" that you reviewed.

    Decision details:
    - Proposal: {{ proposal_name }}
    - Decision: {{ proposal_state }}
    - Decision date: {{ decision_date|datetime_tz }}

    {% if proposal_state == "rejected" and rejection_reason %}Reason: {{ rejection_reason }}{% endif %}

    Thank you for your valuable contribution to the review process. Your expert assessment helped inform this decision.

    View proposal: {{ proposal_url }}

    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "proposal/proposal_decision_for_reviewer_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
        <title>Proposal {{ proposal_state }}</title>
    </head>
    <body>
        <p>Dear {{ reviewer_name }},</p>

        <p>A decision has been made on the proposal "<strong>{{ proposal_name }}</strong>" in call "<strong>{{ call_name }}</strong>" that you reviewed.</p>

        <p><strong>Decision details:</strong></p>
        <ul>
            <li><strong>Proposal:</strong> {{ proposal_name }}</li>
            <li><strong>Decision:</strong> {{ proposal_state }}</li>
            <li><strong>Decision date:</strong> {{ decision_date|datetime_tz }}</li>
        </ul>

        {% if proposal_state == "rejected" and rejection_reason %}
        <p><strong>Reason:</strong> {{ rejection_reason }}</p>
        {% endif %}

        <p>Thank you for your valuable contribution to the review process. Your expert assessment helped inform this decision.</p>

        <p>View proposal: <a href="{{ proposal_url }}">{{ proposal_url }}</a></p>

        <p><em>This is an automated message from {{ site_name }}. Please do not reply to this email.</em></p>
    </body>
    </html>

```

### proposal.proposal_draft_carried_over

Tells a proposal creator that their draft, still open when its round's cut-off passed, has moved on to the call's next round.

#### Templates

=== "proposal/proposal_draft_carried_over_subject.txt"

```txt

    Your draft proposal {{ proposal_name }} now targets the next cut-off of {{ call_name }}

```

=== "proposal/proposal_draft_carried_over_message.txt"

```txt

    Dear {{ proposal_creator_name }},

    Your draft proposal "{{ proposal_name }}" in call "{{ call_name }}" was not submitted before the cut-off of {{ previous_round_name }}.

    It has not been cancelled. It has moved on to the call's next round, with its content, team, documents and requested resources unchanged:
    - Round: {{ round_name }}
    - Opens for submissions: {{ round_start_date|datetime_tz }}
    - Submission deadline: {{ deadline_date|datetime_tz }}

    Your proposal is still in DRAFT state. Submit it before the new deadline to have it considered: {{ proposal_url }}

    This is an automated message from the {{ site_name }}. Please do not reply to this email.

```

=== "proposal/proposal_draft_carried_over_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
        <title>Draft proposal moved to the next round</title>
    </head>
    <body>
        <p>Dear {{ proposal_creator_name }},</p>

        <p>Your draft proposal "{{ proposal_name }}" in call "{{ call_name }}" was not submitted before the cut-off of {{ previous_round_name }}.</p>

        <p>It has not been cancelled. It has moved on to the call's next round, with its content, team, documents and requested resources unchanged:<br>
            - Round: {{ round_name }}<br>
            - Opens for submissions: {{ round_start_date|datetime_tz }}<br>
            - Submission deadline: {{ deadline_date|datetime_tz }}
        </p>

        <p>Your proposal is still in <strong>DRAFT</strong> state. Submit it before the new deadline to have it considered: <a href="{{ proposal_url }}">{{ proposal_url }}</a></p>

        <p>This is an automated message from the {{ site_name }}. Please do not reply to this email.</p>
    </body>
    </html>

```

=== "proposal/access_request_draft_carried_over_subject.txt"

```txt

    Your draft access request {{ proposal_name }} can still be submitted

```

=== "proposal/access_request_draft_carried_over_message.txt"

```txt

    Dear {{ proposal_creator_name }},

    Your access request "{{ proposal_name }}" was still a draft when its submission period ended. It has not been canceled: it moved on, unchanged, to the next review period.

    - Submissions open: {{ round_start_date|datetime_tz }}
    - Submit by: {{ deadline_date|datetime_tz }}

    Submit it to have it reviewed: {{ proposal_url }}

    This is an automated message from the {{ site_name }}. Please do not reply to this email.

```

=== "proposal/access_request_draft_carried_over_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
        <p>Dear {{ proposal_creator_name }},</p>
        <p>Your access request "{{ proposal_name }}" was still a draft when its submission period ended. It has not been canceled: it moved on, unchanged, to the next review period.</p>
        <ul>
            <li>Submissions open: {{ round_start_date|datetime_tz }}</li>
            <li>Submit by: {{ deadline_date|datetime_tz }}</li>
        </ul>
        <p>Submit it to have it reviewed: <a href="{{ proposal_url }}">{{ proposal_url }}</a></p>
        <p>This is an automated message from the {{ site_name }}. Please do not reply to this email.</p>
    </body>
    </html>

```

### proposal.proposal_manager_changed

Tells the new and the previous manager, and the previous applicant, that a proposal was handed over, on a call that keeps one proposal manager per proposal.

#### Templates

=== "proposal/proposal_manager_changed_subject.txt"

```txt

    Proposal {{ proposal_name }} was handed over to {% if is_new_manager %}you{% else %}{{ manager_name }}{% endif %}

```

=== "proposal/proposal_manager_changed_message.txt"

```txt

    Dear {{ recipient_name }},

    {% if is_new_manager %}You are now the manager of the proposal "{{ proposal_name }}" in call "{{ call_name }}"{% if previous_manager_name %}, taking over from {{ previous_manager_name }}{% endif %}. The proposal counts as yours from now on.{% elif is_previous_applicant %}{{ manager_name }} is now the manager and applicant of the proposal "{{ proposal_name }}" in call "{{ call_name }}". You are no longer its applicant, and it no longer counts as yours.{% else %}{{ manager_name }} is now the manager of the proposal "{{ proposal_name }}" in call "{{ call_name }}". You stay on its team as a proposal administrator.{% endif %}

    {% if is_on_team or not is_previous_applicant %}Open the proposal:

    {{ proposal_url }}

    {% endif %}This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "proposal/proposal_manager_changed_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
    <p>Dear {{ recipient_name }},</p>

    <p>{% if is_new_manager %}You are now the manager of the proposal "<strong>{{ proposal_name }}</strong>" in call "<strong>{{ call_name }}</strong>"{% if previous_manager_name %}, taking over from {{ previous_manager_name }}{% endif %}. The proposal counts as yours from now on.{% elif is_previous_applicant %}{{ manager_name }} is now the manager and applicant of the proposal "<strong>{{ proposal_name }}</strong>" in call "<strong>{{ call_name }}</strong>". You are no longer its applicant, and it no longer counts as yours.{% else %}{{ manager_name }} is now the manager of the proposal "<strong>{{ proposal_name }}</strong>" in call "<strong>{{ call_name }}</strong>". You stay on its team as a proposal administrator.{% endif %}</p>

    {% if is_on_team or not is_previous_applicant %}
    <p>Open the proposal:</p>

    <a href="{{ proposal_url }}">{{ proposal_url }}</a>
    {% endif %}

    <p><em>This is an automated message from {{ site_name }}. Please do not reply to this email.</em></p>
    </body>
    </html>

```

### proposal.proposal_manager_message

A message a call manager writes to the applicants or the reviewers of selected proposals. Subject and body are the manager's own text. Each reviewer gets a message of their own, linking to their review.

#### Templates

=== "proposal/proposal_manager_message_subject.txt"

```txt

    {{ subject }}

```

=== "proposal/proposal_manager_message_message.txt"

```txt

    {{ body }}

    Proposal: {{ proposal_name }} (call "{{ call_name }}")
    {% if audience == "reviewers" %}Your review: {{ review_url }}

    You receive this message as a reviewer of this proposal. It was sent by the call manager through {{ site_name }}.{% else %}{{ proposal_url }}

    This message was sent by the call manager through {{ site_name }}.{% endif %}

```

=== "proposal/proposal_manager_message_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
        {{ body|linebreaks }}

        {% if audience == "reviewers" %}
        <p>
            Proposal: {{ proposal_name }} (call "{{ call_name }}")<br>
            Your review: <a href="{{ review_url }}">{{ review_url }}</a>
        </p>

        <p>
            You receive this message as a reviewer of this proposal. It was sent
            by the call manager through {{ site_name }}.
        </p>
        {% else %}
        <p>
            Proposal: {{ proposal_name }} (call "{{ call_name }}")<br>
            <a href="{{ proposal_url }}">{{ proposal_url }}</a>
        </p>

        <p>
            This message was sent by the call manager through {{ site_name }}.
        </p>
        {% endif %}
    </body>
    </html>

```

### proposal.proposal_role_assigned

Tells a user they now hold an evaluator role, such as rapporteur, on a proposal.

#### Templates

=== "proposal/proposal_role_assigned_subject.txt"

```txt

    You are {{ role_name }} for proposal {{ proposal_name }}

```

=== "proposal/proposal_role_assigned_message.txt"

```txt

    Dear {{ holder_name }},

    You have been assigned as {{ role_name }}{% if is_lead %} (lead){% endif %} for the proposal "{{ proposal_name }}" in call "{{ call_name }}".
    {% if coi_confirmation_required %}
    Before the proposal opens to you, please confirm that you have no conflict of interest with it.
    {% endif %}
    Open the proposal:

    {{ proposal_url }}

    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "proposal/proposal_role_assigned_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
    <p>Dear {{ holder_name }},</p>

    <p>You have been assigned as <strong>{{ role_name }}</strong>{% if is_lead %} (lead){% endif %} for the proposal "<strong>{{ proposal_name }}</strong>" in call "<strong>{{ call_name }}</strong>".</p>
    {% if coi_confirmation_required %}
    <p>Before the proposal opens to you, please confirm that you have no conflict of interest with it.</p>
    {% endif %}
    <p>Open the proposal:</p>

    <a href="{{ proposal_url }}">{{ proposal_url }}</a>

    <p><em>This is an automated message from {{ site_name }}. Please do not reply to this email.</em></p>
    </body>
    </html>

```

### proposal.proposal_role_revoked

Tells a user they no longer hold an evaluator role on a proposal.

#### Templates

=== "proposal/proposal_role_revoked_subject.txt"

```txt

    You are no longer {{ role_name }} for proposal {{ proposal_name }}

```

=== "proposal/proposal_role_revoked_message.txt"

```txt

    Dear {{ holder_name }},

    You are no longer {{ role_name }} for the proposal "{{ proposal_name }}" in call "{{ call_name }}". The proposal is no longer available to you through this role.

    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "proposal/proposal_role_revoked_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
    <p>Dear {{ holder_name }},</p>

    <p>You are no longer <strong>{{ role_name }}</strong> for the proposal "<strong>{{ proposal_name }}</strong>" in call "<strong>{{ call_name }}</strong>". The proposal is no longer available to you through this role.</p>

    <p><em>This is an automated message from {{ site_name }}. Please do not reply to this email.</em></p>
    </body>
    </html>

```

### proposal.proposal_state_changed

A notification about the proposal state changes (submitted → in review → accepted/rejected). Deployments that hide calls from applicants (SERVICE_ACCESS_MODE = 'marketplace') send the access_request_* templates below instead, which say the same thing without naming a call or a round. One event, one switch, two sets of words — a deployment only ever sends one of them.

#### Templates

=== "proposal/proposal_state_changed_subject.txt"

```txt

    Proposal state update: {{ proposal_name }} - {{ new_state }}

```

=== "proposal/proposal_state_changed_message.txt"

```txt

    Dear {{ proposal_creator_name }},

    The state of your proposal "{{ proposal_name }}" in call "{{ call_name }}" has been updated.

    State change:
    - Previous state: {{ previous_state }}
    - New state: {{ new_state }}
    - Updated on: {{ update_date|datetime_tz }}

    {% if new_state == 'accepted' %}
    Project created: {{ project_name }}
    Allocation start date: {{ allocation_date|datetime_tz }}
    {% if duration %}Duration: {{ duration }}{% endif %}

    Allocated resources:
    {% for resource in allocated_resources %}
    {{ forloop.counter }}. {{ resource.name }} - {{ resource.provider_name }} - {{ resource.plan_name }} - Provisioned
    {% empty %}
    No resources allocated yet.
    {% endfor %}
    {% endif %}

    {% if new_state == 'rejected' %}
    Feedback: {{ rejection_feedback }}
    {% endif %}

    {% if new_state == 'submitted' %}
    Your proposal has been successfully submitted and will be reviewed according to the review process for this call. You will receive further notifications as your proposal progresses through the review process.
    {% endif %}

    {% if new_state == 'in_review' %}
    Your proposal is now under review. Reviewers will evaluate your proposal based on the criteria specified in the call. This process may take {{ review_period }} days according to the round's review period.
    {% endif %}

    {% if new_state == 'accepted' %}
    Congratulations! Your proposal has been accepted. Resources have been allocated based on your request and a new project has been created. You can access your project by clicking the link below.
    {% endif %}

    {% if new_state == 'rejected' %}
    We regret to inform you that your proposal has not been accepted at this time. Please review any feedback provided above. You may have the opportunity to submit a revised proposal in future rounds.
    {% endif %}

    View Proposal: {{ proposal_url }}
    {% if new_state == 'accepted' and project_url %}
    View Project: {{ project_url }}
    {% endif %}

    This is an automated message from the {{ site_name }}. Please do not reply to this email.

```

=== "proposal/proposal_state_changed_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
        <title>Proposal Status Update</title>
        <style>
            body {
                color: #333;
                max-width: 600px;
                margin: 0 auto;
                padding: 20px;
            }
            .header {
                margin-bottom: 20px;
            }
            .state-change {
                background-color: #f9f9f9;
                padding: 15px;
                border-radius: 5px;
                margin-bottom: 20px;
            }
            .message-box {
                padding: 15px;
                margin: 15px 0;
            }
            .footer {
                margin-top: 30px;
                color: #777;
                border-top: 1px solid #eee;
                padding-top: 10px;
            }
        </style>
    </head>
    <body>
        <div class="header">
            <p>Dear {{ proposal_creator_name }},</p>
            <p>The state of your proposal "<strong>{{ proposal_name }}</strong>" in call "<strong>{{ call_name }}</strong>" has been updated.</p>
        </div>

        <div class="state-change">
            <h3>State change:</h3>
            <ul>
                <li><strong>Previous state:</strong> {{ previous_state }}</li>
                <li><strong>New state:</strong> {{ new_state }}</li>
                <li><strong>Updated on:</strong> {{ update_date|datetime_tz }}</li>
            </ul>

            {% if new_state == 'accepted' %}
            <ul>
                <li><strong>Project created:</strong> {{ project_name }}</li>
                <li><strong>Allocation start date:</strong> {{ allocation_date|datetime_tz }}</li>
                {% if duration %}<li><strong>Duration:</strong> {{ duration }}</li>{% endif %}
            </ul>
            <div>
                <h4>Allocated resources:</h4>
                {% for resource in allocated_resources %}
                <div>
                    <strong>{{ forloop.counter }}.</strong> {{ resource.name }} - {{ resource.provider_name }} - {{ resource.plan_name }} - Provisioned
                </div>
                {% empty %}
                <p><em>No resources allocated yet.</em></p>
                {% endfor %}
            </div>
            {% endif %}

            {% if new_state == 'rejected' %}
            <p><strong>Feedback:</strong> {{ rejection_feedback }}</p>
            {% endif %}
        </div>

        <div class="message-box">
            {% if new_state == 'submitted' %}
            <p>Your proposal has been successfully submitted and will be reviewed according to the review process for this call. You will receive further notifications as your proposal progresses through the review process.</p>
            {% endif %}

            {% if new_state == 'in_review' %}
            <p>Your proposal is now under review. Reviewers will evaluate your proposal based on the criteria specified in the call. This process may take {{ review_period }} days according to the round's review period.</p>
            {% endif %}

            {% if new_state == 'accepted' %}
            <p>Congratulations! Your proposal has been accepted. Resources have been allocated based on your request and a new project has been created. You can access your project by clicking the link below.</p>
            {% endif %}

            {% if new_state == 'rejected' %}
            <p>We regret to inform you that your proposal has not been accepted at this time. Please review any feedback provided above. You may have the opportunity to submit a revised proposal in future rounds.</p>
            {% endif %}
        </div>

        <a href="{{ proposal_url }}">View Proposal</a>
        <br>
        {% if new_state == 'accepted' and project_url %}
        <a href="{{ project_url }}">View Project</a>
        {% endif %}

        <div class="footer">
            <p>This is an automated message from the {{ site_name }}. Please do not reply to this email.</p>
        </div>
    </body>
    </html>

```

=== "proposal/access_request_state_changed_subject.txt"

```txt

    Access request update: {{ proposal_name }} - {{ new_state }}

```

=== "proposal/access_request_state_changed_message.txt"

```txt

    Dear {{ proposal_creator_name }},

    The state of your access request "{{ proposal_name }}" has been updated.

    State change:
    - Previous state: {{ previous_state }}
    - New state: {{ new_state }}
    - Updated on: {{ update_date|datetime_tz }}

    {% if new_state == 'accepted' %}
    Project created: {{ project_name }}
    {% if allocation_date %}Allocation start date: {{ allocation_date|datetime_tz }}
    {% endif %}{% if duration %}Duration: {{ duration }} days
    {% endif %}
    Allocated resources:
    {% for resource in allocated_resources %}
    {{ forloop.counter }}. {{ resource.name }} - {{ resource.provider_name }} - {{ resource.plan_name }} - Provisioned
    {% empty %}
    No resources allocated yet.
    {% endfor %}
    {% endif %}

    {% if new_state == 'rejected' %}
    Feedback: {{ rejection_feedback }}
    {% endif %}

    {% if new_state == 'submitted' %}
    Your access request has been submitted and is now being processed. You will receive further notifications as it moves forward.
    {% endif %}

    {% if new_state == 'in_review' %}
    Your access request is being evaluated. You will be notified as soon as a decision has been made.
    {% endif %}

    {% if new_state == 'accepted' %}
    Your access request has been approved. A project has been created with the resources you asked for, and you can open it using the link below.
    {% endif %}

    {% if new_state == 'rejected' %}
    Your access request has not been approved at this time. Please review any feedback provided above. You are welcome to submit a new request later.
    {% endif %}

    View access request: {{ proposal_url }}
    {% if new_state == 'accepted' and project_url %}
    View Project: {{ project_url }}
    {% endif %}

    This is an automated message from the {{ site_name }}. Please do not reply to this email.

```

=== "proposal/access_request_state_changed_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
        <title>Access Request Update</title>
        <style>
            body {
                color: #333;
                max-width: 600px;
                margin: 0 auto;
                padding: 20px;
            }
            .header {
                margin-bottom: 20px;
            }
            .state-change {
                background-color: #f9f9f9;
                padding: 15px;
                border-radius: 5px;
                margin-bottom: 20px;
            }
            .message-box {
                padding: 15px;
                margin: 15px 0;
            }
            .footer {
                margin-top: 30px;
                color: #777;
                border-top: 1px solid #eee;
                padding-top: 10px;
            }
        </style>
    </head>
    <body>
        <div class="header">
            <p>Dear {{ proposal_creator_name }},</p>
            <p>The state of your access request "<strong>{{ proposal_name }}</strong>" has been updated.</p>
        </div>

        <div class="state-change">
            <h3>State change:</h3>
            <ul>
                <li><strong>Previous state:</strong> {{ previous_state }}</li>
                <li><strong>New state:</strong> {{ new_state }}</li>
                <li><strong>Updated on:</strong> {{ update_date|datetime_tz }}</li>
            </ul>

            {% if new_state == 'accepted' %}
            <ul>
                <li><strong>Project created:</strong> {{ project_name }}</li>
                {% if allocation_date %}<li><strong>Allocation start date:</strong> {{ allocation_date|datetime_tz }}</li>{% endif %}
                {% if duration %}<li><strong>Duration:</strong> {{ duration }} days</li>{% endif %}
            </ul>
            <div>
                <h4>Allocated resources:</h4>
                {% for resource in allocated_resources %}
                <div>
                    <strong>{{ forloop.counter }}.</strong> {{ resource.name }} - {{ resource.provider_name }} - {{ resource.plan_name }} - Provisioned
                </div>
                {% empty %}
                <p><em>No resources allocated yet.</em></p>
                {% endfor %}
            </div>
            {% endif %}

            {% if new_state == 'rejected' %}
            <p><strong>Feedback:</strong> {{ rejection_feedback }}</p>
            {% endif %}
        </div>

        <div class="message-box">
            {% if new_state == 'submitted' %}
            <p>Your access request has been submitted and is now being processed. You will receive further notifications as it moves forward.</p>
            {% endif %}

            {% if new_state == 'in_review' %}
            <p>Your access request is being evaluated. You will be notified as soon as a decision has been made.</p>
            {% endif %}

            {% if new_state == 'accepted' %}
            <p>Your access request has been approved. A project has been created with the resources you asked for, and you can open it using the link below.</p>
            {% endif %}

            {% if new_state == 'rejected' %}
            <p>Your access request has not been approved at this time. Please review any feedback provided above. You are welcome to submit a new request later.</p>
            {% endif %}
        </div>

        <a href="{{ proposal_url }}">View access request</a>
        <br>
        {% if new_state == 'accepted' and project_url %}
        <a href="{{ project_url }}">View Project</a>
        {% endif %}

        <div class="footer">
            <p>This is an automated message from the {{ site_name }}. Please do not reply to this email.</p>
        </div>
    </body>
    </html>

```

### proposal.proposal_submission_deadline_approaching

Reminds proposal creators to submit draft proposals during the last 3 days before the round cutoff.

#### Templates

=== "proposal/proposal_submission_deadline_approaching_subject.txt"

```txt

    Reminder: Proposal {{ proposal_name }} submission deadline approaching for {{ call_name }}

```

=== "proposal/proposal_submission_deadline_approaching_message.txt"

```txt

    Dear {{ proposal_creator_name }},

    This is a friendly reminder that the submission deadline for your draft proposal "{{ proposal_name }}" in call "{{ call_name }}" is approaching.

    Deadline information:
    - Round: {{ round_name }}
    - Submission deadline: {{ deadline_date|datetime_tz }}
    - Time remaining: {{ time_remaining_days }} days {{ time_remaining_hours }} hours

    Your proposal is currently in DRAFT state. To be considered for review, you must submit your proposal before the deadline.

    Please ensure you have completed all required sections and finalized your resource requests before submission.

    Complete and submit proposal: {{ proposal_url }}

    {% if draft_carries_over %}A proposal left in draft state after the deadline moves on to the call's next round and is considered only once it has been submitted there.{% else %}Any proposals left in draft state after the deadline will be automatically canceled and will not be considered for resource allocation.{% endif %}

    This is an automated message from the {{ site_name }}. Please do not reply to this email.

```

=== "proposal/proposal_submission_deadline_approaching_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
        <title>Proposal submission deadline reminder</title>
    </head>
    <body>
        <p>Dear {{ proposal_creator_name }},</p>

        <p>This is a friendly reminder that the submission deadline for your draft proposal "{{ proposal_name }}" in call "{{ call_name }}" is approaching.</p>

        <p><strong>Deadline information:</strong><br>
            - Round: {{ round_name }}<br>
            - Submission deadline: {{ deadline_date|datetime_tz }}<br>
            - Time remaining: {{ time_remaining_days }} days {{ time_remaining_hours }} hours
        </p>

        <p>Your proposal is currently in <strong>DRAFT</strong> state. To be considered for review, you must submit your proposal before the deadline.</p>

        <p>Please ensure you have completed all required sections and finalized your resource requests before submission.</p>

        <p>Complete and submit proposal: <a href="{{ proposal_url }}">{{ proposal_url }}</a></p>

        <p>{% if draft_carries_over %}A proposal left in draft state after the deadline moves on to the call's next round and is considered only once it has been submitted there.{% else %}Any proposals left in draft state after the deadline will be automatically canceled and will not be considered for resource allocation.{% endif %}</p>

        <p>This is an automated message from the {{ site_name }}. Please do not reply to this email.</p>
    </body>
    </html>

```

=== "proposal/access_request_submission_deadline_approaching_subject.txt"

```txt

    Reminder: submit your access request {{ proposal_name }}

```

=== "proposal/access_request_submission_deadline_approaching_message.txt"

```txt

    Dear {{ proposal_creator_name }},

    Your access request "{{ proposal_name }}" is still a draft. Submit it by {{ deadline_date|datetime_tz }} ({{ time_remaining_days }} days {{ time_remaining_hours }} hours from now) to have it reviewed.

    Complete and submit the request: {{ proposal_url }}

    {% if draft_carries_over %}A request still in draft after that date stays a draft and can be submitted for the next review period.{% else %}A request still in draft after that date is canceled.{% endif %}

    This is an automated message from the {{ site_name }}. Please do not reply to this email.

```

=== "proposal/access_request_submission_deadline_approaching_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
        <p>Dear {{ proposal_creator_name }},</p>
        <p>Your access request "{{ proposal_name }}" is still a draft. Submit it by {{ deadline_date|datetime_tz }} ({{ time_remaining_days }} days {{ time_remaining_hours }} hours from now) to have it reviewed.</p>
        <p>Complete and submit the request: <a href="{{ proposal_url }}">{{ proposal_url }}</a></p>
        <p>{% if draft_carries_over %}A request still in draft after that date stays a draft and can be submitted for the next review period.{% else %}A request still in draft after that date is canceled.{% endif %}</p>
        <p>This is an automated message from the {{ site_name }}. Please do not reply to this email.</p>
    </body>
    </html>

```

### proposal.proposal_withdrawn

Notifies call managers that an applicant withdrew a submitted proposal from evaluation.

#### Templates

=== "proposal/proposal_withdrawn_subject.txt"

```txt

    Proposal withdrawn: {{ proposal_name }}

```

=== "proposal/proposal_withdrawn_message.txt"

```txt

    Dear call manager,

    {{ withdrawn_by }} withdrew the proposal "{{ proposal_name }}" from evaluation in the call "{{ call_name }}", round "{{ round_name }}".{% if reason %}

    Reason given: {{ reason }}{% endif %}

    Its unfinished steps were skipped, reviews still being written were closed and unanswered review assignments lapsed. Nothing is left to do on it.

    You can view the proposal here:
    {{ proposal_url }}

    This is an automated message from the {{ site_name }}. Please do not reply to this email.

```

=== "proposal/proposal_withdrawn_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
        <p>Dear call manager,</p>
        <p>
            {{ withdrawn_by }} withdrew the proposal "{{ proposal_name }}" from evaluation in the call "{{ call_name }}", round "{{ round_name }}".
            {% if reason %}<br>Reason given: {{ reason }}{% endif %}
        </p>
        <p>
            Its unfinished steps were skipped, reviews still being written were closed and unanswered review assignments lapsed. Nothing is left to do on it.
        </p>
        <p>
            You can view the proposal here:<br>
            <a href="{{ proposal_url }}">{{ proposal_url }}</a>
        </p>
        <p>
            This is an automated message from the {{ site_name }}. Please do not reply to this email.
        </p>
    </body>
    </html>

```

### proposal.requested_offering_created

Tells the offering's managers and its provider's owners that a call requests the offering, and asks the owners to add offering managers where the call's workflow needs the offering's team and it has none.

#### Templates

=== "proposal/requested_offering_created_subject.txt"

```txt

    Call {{ call_name }} requests your offering {{ offering_name }}

```

=== "proposal/requested_offering_created_message.txt"

```txt

    Hello,

    {{ call_managing_organisation }} asks to include the offering "{{ offering_name }}" of {{ provider_name }} in the call "{{ call_name }}".{% if requested_by %} The request was made by {{ requested_by }}.{% endif %}
    {% if message %}
    Their message:
    {{ message }}
    {% endif %}
    Accept or reject the request:
    {{ requests_url }}
    {% if team_steps %}
    The call's workflow hands work to the offering's team in these steps: {{ team_steps }}. The offering's managers do it; the call cannot invite them.
    {% if needs_offering_managers %}
    The offering has no offering manager yet, so nobody could do that work. Add offering managers on the offering's Team tab:
    {{ team_url }}
    {% endif %}{% endif %}
    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "proposal/requested_offering_created_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
        <title>Call {{ call_name }} requests your offering {{ offering_name }}</title>
    </head>
    <body>
        <p>Hello,</p>

        <p><strong>{{ call_managing_organisation }}</strong> asks to include the offering "<strong>{{ offering_name }}</strong>" of {{ provider_name }} in the call "<strong>{{ call_name }}</strong>".{% if requested_by %} The request was made by {{ requested_by }}.{% endif %}</p>

        {% if message %}
        <p><strong>Their message:</strong><br>{{ message|linebreaksbr }}</p>
        {% endif %}

        <p>Accept or reject the request:<br>
        <a href="{{ requests_url }}">{{ requests_url }}</a></p>

        {% if team_steps %}
        <p>The call's workflow hands work to the offering's team in these steps: <strong>{{ team_steps }}</strong>. The offering's managers do it; the call cannot invite them.</p>
        {% if needs_offering_managers %}
        <p><strong>The offering has no offering manager yet</strong>, so nobody could do that work. Add offering managers on the offering's Team tab:<br>
        <a href="{{ team_url }}">{{ team_url }}</a></p>
        {% endif %}
        {% endif %}

        <p><em>This is an automated message from {{ site_name }}. Please do not reply to this email.</em></p>
    </body>
    </html>

```

### proposal.requested_offering_decision

A notification to call manager about the decision on requested offering (accepted/rejected).

#### Templates

=== "proposal/requested_offering_decision_subject.txt"

```txt

    Offering request {{ decision }}: {{ offering_name }}

```

=== "proposal/requested_offering_decision_message.txt"

```txt

    Dear call manager,

    The provider has {{ decision }} the request to include offering "{{ offering_name }}" in call "{{ call_name }}".

    Offering details:
    - Offering: {{ offering_name }}
    - Provider: {{ provider_name }}
    - Decision Date: {{ decision_date|datetime_tz }}
    - State: {{ decision }}

    {% if decision == "accepted" %}This offering is now available for selection in proposals submitted to this call.{% endif %}

    {% if decision == "rejected" %}{% if reason %}The provider gave this reason:
    {{ reason }}

    {% endif %}You may need to look for alternative offerings.{% endif %}

    You can view the call details and manage offerings by visiting:
    {{ call_url }}

    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "proposal/requested_offering_decision_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
        <title>Offering request {{ decision }}</title>
    </head>
    <body>
        <p>Dear call manager,</p>

        <p>The provider has <strong>{{ decision }}</strong> the request to include offering "<strong>{{ offering_name }}</strong>" in call "<strong>{{ call_name }}</strong>".</p>

        <p><strong>Offering details:</strong></p>
        <ul>
            <li><strong>Offering:</strong> {{ offering_name }}</li>
            <li><strong>Provider:</strong> {{ provider_name }}</li>
            <li><strong>Decision Date:</strong> {{ decision_date|datetime_tz }}</li>
            <li><strong>State:</strong> {{ decision }}</li>
        </ul>

        {% if decision == "accepted" %}
        <p>This offering is now available for selection in proposals submitted to this call.</p>
        {% endif %}

        {% if decision == "rejected" %}
        {% if reason %}<p>The provider gave this reason:</p><blockquote>{{ reason }}</blockquote>{% endif %}
        <p>You may need to look for alternative offerings.</p>
        {% endif %}

        <p>You can view the call details and manage offerings by visiting:<br>
        <a href="{{ call_url }}">{{ call_url }}</a></p>

        <p><em>This is an automated message from {{ site_name }}. Please do not reply to this email.</em></p>
    </body>
    </html>

```

### proposal.review_assigned

A notification to a reviewer about a new review assignment.

#### Templates

=== "proposal/review_assigned_subject.txt"

```txt

    New review assignment: {{ proposal_name }}

```

=== "proposal/review_assigned_message.txt"

```txt

    Dear {{ reviewer_name }},

    You have been assigned to review a proposal in call "{{ call_name }}".

    Proposal details:
    - Proposal name: {{ proposal_name }}
    {% if proposal_creator_name %}- Submitted by: {{ proposal_creator_name }}
    {% endif %}- Date submitted: {{ submission_date|datetime_tz }}
    - Review deadline: {{ review_deadline|datetime_tz }}

    Please log in to the platform to review the proposal. You can accept or reject this review assignment by visiting:

    {{ link_to_reviews_list }}

    If you accept this assignment, you'll be able to access the full proposal content and submit your review.

    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "proposal/review_assigned_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
    <p>Dear {{ reviewer_name }},</p>

    <p>You have been assigned to review a proposal in call "<strong>{{ call_name }}</strong>".</p>

    <p><strong>Proposal details:</strong></p>
    <ul>
        <li><strong>Proposal name:</strong> {{ proposal_name }}</li>
        {% if proposal_creator_name %}<li><strong>Submitted by:</strong> {{ proposal_creator_name }}</li>{% endif %}
        <li><strong>Date submitted:</strong> {{ submission_date|datetime_tz }}</li>
        <li><strong>Review deadline:</strong> {{ review_deadline|datetime_tz }}</li>
    </ul>

    <p>Please log in to the platform to review the proposal. You can accept or reject this review assignment by visiting:</p>

    <a href="{{ link_to_reviews_list }}">{{ link_to_reviews_list }}</a>

    <p>If you accept this assignment, you'll be able to access the full proposal content and submit your review.</p>

    <p><em>This is an automated message from {{ site_name }}. Please do not reply to this email.</em></p>
    </body>
    </html>

```

### proposal.review_deadline_approaching

Reminds reviewers to submit in-review assignments 3 days before deadline.

#### Templates

=== "proposal/review_deadline_approaching_subject.txt"

```txt

    Reminder: Review due in {{ time_remaining_days }} days for {{ proposal_name }}

```

=== "proposal/review_deadline_approaching_message.txt"

```txt

    Dear {{ reviewer_name }},

    This is a friendly reminder that your review for the proposal "{{ proposal_name }}" in call "{{ call_name }}" is due soon.

    Review deadline:
    - Due date: {{ review_deadline|datetime_tz }}
    - Time remaining: {{ time_remaining_days }} days

    Please log in to the platform to complete and submit your review as soon as possible. If you have any questions or need assistance, please contact the call manager.

    Continue review: {{ review_url }}

    This is an automated message from the {{ site_name }}. Please do not reply to this email.

```

=== "proposal/review_deadline_approaching_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
        <title>Review deadline reminder</title>
    </head>
    <body>
        <p>Dear {{ reviewer_name }},</p>

        <p>This is a friendly reminder that your review for the proposal "{{ proposal_name }}" in call "{{ call_name }}" is due soon.</p>

        <p><strong>Review deadline:</strong><br>
            - Due date: {{ review_deadline|datetime_tz }}<br>
            - Time remaining: {{ time_remaining_days }} days
        </p>

        <p>Please log in to the platform to complete and submit your review as soon as possible. If you have any questions or need assistance, please contact the call manager.</p>

        <p>Continue review: <a href="{{ review_url }}">{{ review_url }}</a></p>

        <p>This is an automated message from the {{ site_name }}. Please do not reply to this email.</p>
    </body>
    </html>

```

### proposal.review_rejected

A notification to the call managers about a rejected review.

#### Templates

=== "proposal/review_rejected_subject.txt"

```txt

    Alert: review assignment rejected for {{ proposal_name }}

```

=== "proposal/review_rejected_message.txt"

```txt

    Dear call manager,

    A reviewer has rejected their assignment to review proposal "{{ proposal_name }}" in call "{{ call_name }}".

    Assignment details:
    - Reviewer: {{ reviewer_name }}
    - Assigned date: {{ assign_date|datetime_tz }}
    - Rejected date: {{ rejection_date|datetime_tz }}
    {% if decline_reason %}- Reason: {{ decline_reason }}
    {% endif %}
    ACTION REQUIRED: Please assign a new reviewer to maintain the minimum required number of reviews for this proposal.

    Review Progress:
    - Submitted reviews: {{ submitted_reviews }}
    - Pending reviews: {{ pending_reviews }}
    - Rejected reviews: {{ rejected_reviews }}

    You can assign a new reviewer by visiting:
    {{ create_review_link }}

    This is an automated message from the {{ site_name }}. Please do not reply to this email.

```

=== "proposal/review_rejected_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
        <title>Reviewer Assignment Rejected</title>
    </head>
    <body>
        <p>Dear call manager,</p>

        <p>A reviewer has rejected their assignment to review proposal "{{ proposal_name }}" in call "{{ call_name }}".</p>

        <p>
            <strong>Assignment details:</strong><br>
            - Reviewer: {{ reviewer_name }}<br>
            - Assigned date: {{ assign_date|datetime_tz }}<br>
            - Rejected date: {{ rejection_date|datetime_tz }}{% if decline_reason %}<br>
            - Reason: {{ decline_reason|linebreaksbr }}{% endif %}
        </p>

        <p>
            <strong style="color: #d9534f;">ACTION REQUIRED:</strong> Please assign a new reviewer to maintain the minimum required number of reviews for this proposal.
        </p>

        <p>
            <strong>Review Progress:</strong><br>
            - Submitted reviews: {{ submitted_reviews }}<br>
            - Pending reviews: {{ pending_reviews }}<br>
            - Rejected reviews: {{ rejected_reviews }}<br>
        </p>

        <p>
            You can assign a new reviewer by visiting:<br>
            <a href="{{ create_review_link }}">{{ create_review_link }}</a>
        </p>

        <p>
            This is an automated message from the {{ site_name }}. Please do not reply to this email.
        </p>
    </body>
    </html>

```

### proposal.reviewer_assignment_invitation

Sent to a reviewer when a call manager sends them a batch of proposals to accept or decline.

#### Templates

=== "proposal/reviewer_assignment_invitation_subject.txt"

```txt

    You have {{ items_count }} proposal{{ items_count|pluralize }} to review for "{{ call_name }}"

```

=== "proposal/reviewer_assignment_invitation_message.txt"

```txt

    Dear {{ reviewer_name }},

    You have been asked to review {{ items_count }} proposal{{ items_count|pluralize }} in the call "{{ call_name }}" on {{ site_name }}:
    {% for proposal in proposals %}
    - {{ proposal.name }}{% if proposal.summary %}
      {{ proposal.summary }}{% endif %}{% endfor %}
    {% if manager_notes %}
    Note from the call manager:
    {{ manager_notes }}
    {% endif %}
    Please accept or decline each proposal by {{ expires_at|datetime_tz }}:

    {{ link }}

    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "proposal/reviewer_assignment_invitation_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
    <p>Dear {{ reviewer_name }},</p>

    <p>You have been asked to review {{ items_count }} proposal{{ items_count|pluralize }} in the call "<strong>{{ call_name }}</strong>" on {{ site_name }}:</p>

    <ul>
    {% for proposal in proposals %}
        <li><strong>{{ proposal.name }}</strong>{% if proposal.summary %}<br>{{ proposal.summary }}{% endif %}</li>
    {% endfor %}
    </ul>

    {% if manager_notes %}
    <p><strong>Note from the call manager:</strong><br>{{ manager_notes|linebreaksbr }}</p>
    {% endif %}

    <p>Please accept or decline each proposal by <strong>{{ expires_at|datetime_tz }}</strong>:</p>

    <p><a href="{{ link }}">{{ link }}</a></p>

    <p><em>This is an automated message from {{ site_name }}. Please do not reply to this email.</em></p>
    </body>
    </html>

```

### proposal.reviewer_invitation

Sent to a person invited to join the reviewer pool for a call.

#### Templates

=== "proposal/reviewer_invitation_subject.txt"

```txt

    You are invited to join the reviewer pool for "{{ call_name }}"

```

=== "proposal/reviewer_invitation_message.txt"

```txt

    You have been invited by {{ invited_by_name }} to join the reviewer pool for the call "{{ call_name }}" on {{ site_name }}.

    {% if invitation_message %}Their message:

    {{ invitation_message }}

    {% endif %}To accept or decline this invitation, please follow the link below:

    {{ invitation_link }}

    If you do not yet have an account, you will need to register and create a reviewer profile before accepting.

    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "proposal/reviewer_invitation_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
    <p>You have been invited by <strong>{{ invited_by_name }}</strong> to join the reviewer pool for the call "<strong>{{ call_name }}</strong>" on {{ site_name }}.</p>

    {% if invitation_message %}
    <p>Their message:</p>

    <blockquote>{{ invitation_message|linebreaksbr }}</blockquote>
    {% endif %}
    <p>To accept or decline this invitation, please follow the link below:</p>

    <p><a href="{{ invitation_link }}">{{ invitation_link }}</a></p>

    <p>If you do not yet have an account, you will need to register and create a reviewer profile before accepting.</p>

    <p><em>This is an automated message from {{ site_name }}. Please do not reply to this email.</em></p>
    </body>
    </html>

```

### proposal.reviewer_pool_invitation_expired

Sent once to the call manager who invited a reviewer to the pool when the invitation expires without an answer.

#### Templates

=== "proposal/reviewer_pool_invitation_expired_subject.txt"

```txt

    Reviewer pool invitation for "{{ call_name }}" has expired

```

=== "proposal/reviewer_pool_invitation_expired_message.txt"

```txt

    Dear call manager,

    The invitation you sent to {{ invitee_name }} to join the reviewer pool for the call "{{ call_name }}" has expired without an answer.

    Invited: {{ invited_at|datetime_tz }}
    Expired: {{ expired_at|datetime_tz }}

    The invitation can no longer be accepted or declined. You can send it again from the call's reviewer pool, which gives it a new expiry date:

    {{ reviewer_pool_url }}

    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "proposal/reviewer_pool_invitation_expired_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Reviewer pool invitation expired</title>
    </head>
    <body>
        <p>Dear call manager,</p>

        <p>The invitation you sent to <strong>{{ invitee_name }}</strong> to join the reviewer pool for the call "<strong>{{ call_name }}</strong>" has expired without an answer.</p>

        <ul>
            <li><strong>Invited:</strong> {{ invited_at|datetime_tz }}</li>
            <li><strong>Expired:</strong> {{ expired_at|datetime_tz }}</li>
        </ul>

        <p>The invitation can no longer be accepted or declined. You can send it again from the call's reviewer pool, which gives it a new expiry date: <a href="{{ reviewer_pool_url }}">{{ reviewer_pool_url }}</a></p>

        <p><em>This is an automated message from {{ site_name }}. Please do not reply to this email.</em></p>
    </body>
    </html>

```

### proposal.reviews_complete

Notifies call managers when all required reviews for a proposal have been submitted, providing a summary.

#### Templates

=== "proposal/reviews_complete_subject.txt"

```txt

    All reviews complete for proposal: {{ proposal_name }}

```

=== "proposal/reviews_complete_message.txt"

```txt

    Dear call manager,

    All required reviews have been completed for proposal "{{ proposal_name }}" in call "{{ call_name }}".

    Review summary:
    - Proposal: {{ proposal_name }}
    - Submitted by: {{ submitter_name }}
    - Number of submitted reviews: {{ reviews_count }}
    - Average score: {% if average_score is not None %}{{ average_score }}/{{ max_score }}{% else %}not rated{% endif %}

    Review details:
    {% for r in reviews %}{{ forloop.counter }}. {{ r.reviewer_name }} - {% if r.score is not None %}{{ r.score }}/{{ r.max_score }}{% else %}not rated{% endif %} - {{ r.submitted_at|datetime_tz }}
    {% for c in r.criteria %}   - {{ c.name }}: {% if c.score is not None %}{{ c.score }}/{{ criterion_max_score }}{% else %}not rated{% endif %}
    {% endfor %}{% empty %}No individual reviews available.
    {% endfor %}
    ACTION REQUIRED: Please review the evaluation and make a decision on this proposal.

    Review & decide: {{ proposal_url }}

    This is an automated message from the {{ site_name }}. Please do not reply to this email.

```

=== "proposal/reviews_complete_message.html"

```txt

    <html lang="en">
      <head>
        <meta charset="utf-8" />
        <title>Reviews completed</title>
      </head>
      <body>
        <p>Dear call manager,</p>

        <p>
          All required reviews have been completed for proposal
          "<strong>{{ proposal_name }}</strong>" in call
          "<strong>{{ call_name }}</strong>".
        </p>

        <h3>Review summary</h3>
        <ul>
          <li><strong>Proposal:</strong> {{ proposal_name }}</li>
          <li><strong>Submitted by:</strong> {{ submitter_name }}</li>
          <li><strong>Number of submitted reviews:</strong> {{ reviews_count }}</li>
          <li><strong>Average score:</strong> {% if average_score is not None %}{{ average_score }}/{{ max_score }}{% else %}not rated{% endif %}</li>
        </ul>

        <h3>Review details</h3>
        <ol>
          {% for r in reviews %}
          <li>
            <strong>{{ r.reviewer_name }}</strong>
            &nbsp;-&nbsp;{% if r.score is not None %}{{ r.score }}/{{ r.max_score }}{% else %}not rated{% endif %}
            &nbsp;-&nbsp;{{ r.submitted_at|datetime_tz }}
            {% if r.criteria %}
            <ul>
              {% for c in r.criteria %}
              <li>{{ c.name }}: {% if c.score is not None %}{{ c.score }}/{{ criterion_max_score }}{% else %}not rated{% endif %}</li>
              {% endfor %}
            </ul>
            {% endif %}
          </li>
          {% empty %}
          <li>No individual reviews available.</li>
          {% endfor %}
        </ol>

        <p>
          ACTION REQUIRED: Please review the evaluation and make a decision on this proposal.
        </p>

        <p>
          <a href="{{ proposal_url }}">
            {{ proposal_url }}
          </a>
        </p>

        <p>
          This is an automated message from the {{ site_name }}. Please do not reply to this email.
        </p>
      </body>
    </html>

```

### proposal.round_closing_for_managers

Notifies call managers that a round has ended, with a summary of proposals and reviews.

#### Templates

=== "proposal/round_closing_for_managers_subject.txt"

```txt

    Round closed: {{ round_name }} - {{ call_name }}

```

=== "proposal/round_closing_for_managers_message.txt"

```txt

    Dear call manager,

    The round "{{ round_name }}" for call "{{ call_name }}" has now closed.

    Round summary:
    - Total proposals submitted: {{ total_proposals }}
    - Reviews on record: {{ total_reviews }}
    - Start date: {{ start_date|datetime_tz }}
    - Closed date: {{ close_date|datetime_tz }}

    No further proposals can be submitted to this round. Proposals that had not been
    accepted or rejected by the cutoff are cancelled automatically, drafts included,
    so only proposals with a final decision remain.

    You can view the round details and manage proposals by visiting:
    {{ round_url }}

    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "proposal/round_closing_for_managers_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Round closed</title>
    </head>
    <body>
        <p>Dear call manager,</p>

        <p>The round "{{ round_name }}" for call "{{ call_name }}" has now closed.</p>

        <h4>Round summary:</h4>
        <ul>
            <li><strong>Total proposals submitted:</strong> {{ total_proposals }}</li>
            <li><strong>Reviews on record:</strong> {{ total_reviews }}</li>
            <li><strong>Start date:</strong> {{ start_date|datetime_tz }}</li>
            <li><strong>Closed date:</strong> {{ close_date|datetime_tz }}</li>
        </ul>

        <p>No further proposals can be submitted to this round. Proposals that had not been accepted or rejected by the cutoff are cancelled automatically, drafts included, so only proposals with a final decision remain.</p>

        <p>You can view the round details and manage proposals by visiting: <a href="{{ round_url }}">{{ round_url }}</a></p>

        <p>
            This is an automated message from the {{ site_name }}. Please do not reply to this email.
        </p>
    </body>
    </html>

```

### proposal.round_opening_for_reviewers

A notification to reviewers about a new call round opening.

#### Templates

=== "proposal/round_opening_for_reviewers_subject.txt"

```txt

    New review round opening: {{ call_name }}

```

=== "proposal/round_opening_for_reviewers_message.txt"

```txt

    Dear {{ reviewer_name }},

    A new review round is opening for call "{{ call_name }}" where you are registered as a reviewer.

    Round details:
    - Round: {{ round_name }}
    - Submission period: {{ start_date|datetime_tz }} to {{ end_date|datetime_tz }}

    You may be assigned proposals to review once they are submitted. Please ensure your availability during the review period.

    If you anticipate any conflicts or periods of unavailability during this time, please notify the call manager as soon as possible.

    View call details: {{ call_url }}

    This is an automated message from the {{ site_name }}. Please do not reply to this email.

```

=== "proposal/round_opening_for_reviewers_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
        <title>New round opening</title>
    </head>
    <body>
        <p>Dear {{ reviewer_name }},</p>

        <p>A new review round is opening for call "<strong>{{ call_name }}</strong>" where you are registered as a reviewer.</p>

        <h4>Round details:</h4>
        <ul>
          <li><strong>Round:</strong> {{ round_name }}</li>
          <li><strong>Submission period:</strong> {{ start_date|datetime_tz }} to {{ end_date|datetime_tz }}</li>
        </ul>

        <p>You may be assigned proposals to review once they are submitted. Please ensure your availability during the review period.</p>

        <p>If you anticipate any conflicts or periods of unavailability during this time, please notify the call manager as soon as possible.</p>
        <p>View call details: <a href="{{ call_url }}">{{ call_url }}</a></p>

        <p><em>This is an automated message from the {{ site_name }}. Please do not reply to this email.</em></p>

    </body>
    </html>

```

### proposal.round_report_requested

Asks an evaluator for their round report when a step run once per round is opened, and reminds them before it is due.

#### Templates

=== "proposal/round_report_requested_subject.txt"

```txt

    {% if days_left %}Round report due in {{ days_left }} day{{ days_left|pluralize }}{% else %}Round report requested{% endif %}: {{ step_name }} - {{ call_name }}

```

=== "proposal/round_report_requested_message.txt"

```txt

    Dear evaluator,

    {% if days_left %}Your round report for the step "{{ step_name }}" of the round "{{ round_name }}" of the call "{{ call_name }}" is due in {{ days_left }} day{{ days_left|pluralize }} and has not been submitted yet.{% else %}The step "{{ step_name }}" of the round "{{ round_name }}" of the call "{{ call_name }}" has been opened for the round. You are asked for one round report covering the {{ proposals_count }} proposal{{ proposals_count|pluralize }} you hold this step for.{% endif %}
    {% if due_at %}
    The report is due on {{ due_at|datetime_tz }}.
    {% endif %}
    You can write and submit the report here:
    {{ report_url }}

    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "proposal/round_report_requested_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Round report requested</title>
    </head>
    <body>
        <p>Dear evaluator,</p>

        {% if days_left %}
        <p>Your round report for the step "{{ step_name }}" of the round "{{ round_name }}" of the call "{{ call_name }}" is due in {{ days_left }} day{{ days_left|pluralize }} and has not been submitted yet.</p>
        {% else %}
        <p>The step "{{ step_name }}" of the round "{{ round_name }}" of the call "{{ call_name }}" has been opened for the round. You are asked for one round report covering the {{ proposals_count }} proposal{{ proposals_count|pluralize }} you hold this step for.</p>
        {% endif %}

        {% if due_at %}<p>The report is due on {{ due_at|datetime_tz }}.</p>{% endif %}

        <p>You can write and submit the report here: <a href="{{ report_url }}">{{ report_url }}</a></p>

        <p>
            This is an automated message from the {{ site_name }}. Please do not reply to this email.
        </p>
    </body>
    </html>

```

### proposal.round_results_adopted

Tells call managers that a round's results were adopted, so they can be published.

#### Templates

=== "proposal/round_results_adopted_subject.txt"

```txt

    Results adopted: {{ round_name }} - {{ call_name }}

```

=== "proposal/round_results_adopted_message.txt"

```txt

    Dear call manager,

    The results of the round "{{ round_name }}" of the call "{{ call_name }}" were adopted on {{ adopted_at|datetime_tz }}. {{ recorded_by }} recorded the adoption.

    The round's results can now be published to the applicants.

    You can view the round here:
    {{ round_url }}

    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "proposal/round_results_adopted_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Round results adopted</title>
    </head>
    <body>
        <p>Dear call manager,</p>

        <p>The results of the round "{{ round_name }}" of the call "{{ call_name }}" were adopted on {{ adopted_at|datetime_tz }}. {{ recorded_by }} recorded the adoption.</p>

        <p>The round's results can now be published to the applicants.</p>

        <p>You can view the round here: <a href="{{ round_url }}">{{ round_url }}</a></p>

        <p>
            This is an automated message from the {{ site_name }}. Please do not reply to this email.
        </p>
    </body>
    </html>

```

### proposal.round_step_opened

Tells call managers that a step run once per round was opened for a round, with how many reports were asked for.

#### Templates

=== "proposal/round_step_opened_subject.txt"

```txt

    Step opened for the round: {{ step_name }} - {{ round_name }} - {{ call_name }}

```

=== "proposal/round_step_opened_message.txt"

```txt

    Dear call manager,

    {{ opened_by }} opened the step "{{ step_name }}" of the round "{{ round_name }}" of the call "{{ call_name }}" for the round. {{ proposals_count }} proposal{{ proposals_count|pluralize }} stand{{ proposals_count|pluralize:"s," }} at the step, and {{ reports_count }} round report{{ reports_count|pluralize }} {{ reports_count|pluralize:"was,were" }} asked for.
    {% if due_at %}
    The step is due on {{ due_at|datetime_tz }}.
    {% endif %}
    You can follow the round here:
    {{ round_url }}

    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "proposal/round_step_opened_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Step opened for the round</title>
    </head>
    <body>
        <p>Dear call manager,</p>

        <p>{{ opened_by }} opened the step "{{ step_name }}" of the round "{{ round_name }}" of the call "{{ call_name }}" for the round. {{ proposals_count }} proposal{{ proposals_count|pluralize }} stand{{ proposals_count|pluralize:"s," }} at the step, and {{ reports_count }} round report{{ reports_count|pluralize }} {{ reports_count|pluralize:"was,were" }} asked for.</p>

        {% if due_at %}<p>The step is due on {{ due_at|datetime_tz }}.</p>{% endif %}

        <p>You can follow the round here: <a href="{{ round_url }}">{{ round_url }}</a></p>

        <p>
            This is an automated message from the {{ site_name }}. Please do not reply to this email.
        </p>
    </body>
    </html>

```

### proposal.workflow_step_event

Sent when a call's workflow notification rule fires: a workflow step started, completed, was rejected, expired, or its deadline is approaching. Audience is configured per call and step.

#### Templates

=== "proposal/workflow_step_event_subject.txt"

```txt

    {% if trigger == "deadline_approaching" %}Reminder: {{ step_name }} for "{{ proposal_name }}" is due in {{ days_before }} day{{ days_before|pluralize }}{% elif trigger == "step_started" %}{{ step_name }} has started for "{{ proposal_name }}"{% elif trigger == "step_completed" %}{{ step_name }} completed for "{{ proposal_name }}"{% elif trigger == "step_rejected" %}"{{ proposal_name }}" was rejected at {{ step_name }}{% elif trigger == "step_expired" %}{{ step_name }} for "{{ proposal_name }}" has expired{% elif trigger == "changes_requested" %}Changes requested to "{{ proposal_name }}"{% elif trigger == "changes_submitted" %}Changes submitted to "{{ proposal_name }}"{% elif trigger == "changes_lapsed" %}Changes to "{{ proposal_name }}" were not submitted in time{% elif trigger == "contribution_reopened" %}Your contribution to {{ step_name }} for "{{ proposal_name }}" was reopened{% elif trigger == "contribution_submitted" %}A contribution to {{ step_name }} for "{{ proposal_name }}" was submitted{% elif trigger == "contribution_declined" %}A contribution to {{ step_name }} for "{{ proposal_name }}" was declined{% elif trigger == "approval_requested" %}{{ step_name }} for "{{ proposal_name }}" awaits your approval{% elif trigger == "approval_due" %}Reminder: your approval of {{ step_name }} for "{{ proposal_name }}" is due in {{ days_before }} day{{ days_before|pluralize }}{% elif trigger == "contribution_approved" %}Your contribution to {{ step_name }} for "{{ proposal_name }}" was approved{% elif trigger == "review_closed" %}{{ step_name }} for "{{ proposal_name }}" was completed without your review{% else %}Update on "{{ proposal_name }}"{% endif %}

```

=== "proposal/workflow_step_event_message.txt"

```txt

    Dear {% if is_applicant %}applicant{% else %}colleague{% endif %},

    {% if trigger == "deadline_approaching" %}The "{{ step_name }}" step for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} is due on {{ deadline|datetime_tz }} — in {{ days_before }} day{{ days_before|pluralize }}.{% if is_applicant %} Please respond before the deadline.{% else %} Please complete the step or follow up before it expires.{% endif %}
    {% elif trigger == "step_started" %}The "{{ step_name }}" step has started for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %}.{% if deadline %} It is due on {{ deadline|datetime_tz }}.{% endif %}
    {% elif trigger == "step_completed" %}The "{{ step_name }}" step has been completed for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %}.{% if outcome %} Outcome: {{ outcome }}.{% endif %}{% if outcome_reason %}
    Reason: {{ outcome_reason }}{% endif %}
    {% elif trigger == "step_rejected" %}{% if names_calls %}Proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}Access request "{{ proposal_name }}"{% endif %} was rejected at the "{{ step_name }}" step.{% if outcome_reason %}
    Reason: {{ outcome_reason }}{% endif %}
    {% elif trigger == "step_expired" %}The "{{ step_name }}" step for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} has expired without being completed.{% if not is_applicant %} Please follow up so the workflow can continue.{% endif %}
    {% elif trigger == "changes_requested" %}Changes have been requested at the "{{ step_name }}" step to {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %}.{% if message %}

    {{ message }}{% endif %}{% if unlocked_parts %}

    You may now edit: {{ unlocked_parts|join:", " }}.{% endif %}{% if due_at %} Please submit the changes by {{ due_at|datetime_tz }}.{% else %} Please submit the changes once they are made.{% endif %}
    {% elif trigger == "changes_submitted" %}{% if submitted_requests|length > 1 %}The changes requested at the steps {% for request in submitted_requests %}"{{ request.step_name }}"{% if not forloop.last %}, {% endif %}{% endfor %} have been submitted for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %}. Parts that were open for changes:
    {% for request in submitted_requests %}- {{ request.step_name }}: {{ request.unlocked_parts|join:", " }}
    {% endfor %}The steps are back with you.{% else %}The changes requested at the "{{ step_name }}" step have been submitted for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %}.{% for request in submitted_requests %} Parts that were open for changes: {{ request.unlocked_parts|join:", " }}.{% endfor %} The step is back with you.{% endif %}
    {% elif trigger == "changes_lapsed" %}The changes requested at the "{{ step_name }}" step to {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} were not submitted by their due date. The step is back with you.
    {% elif trigger == "contribution_reopened" %}Your contribution to the "{{ step_name }}" step for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} has been reopened. Please revise and submit it again{% if due_at %} by {{ due_at|datetime_tz }}{% endif %}.{% if message %}

    {{ message }}{% endif %}
    {% elif trigger == "contribution_submitted" %}A contribution to the "{{ step_name }}" step for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} has been submitted.{% if counts %} {{ counts.submitted }} of {{ counts.expected }} submitted so far.{% endif %}
    {% elif trigger == "contribution_declined" %}A contribution to the "{{ step_name }}" step for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} has been declined by its contributor. Someone else may need to take it on.
    {% elif trigger == "approval_requested" %}The contribution to the "{{ step_name }}" step for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} has been submitted and awaits your approval. Please read it, then approve it or return it with your comments{% if due_at %} by {{ due_at|datetime_tz }}{% endif %}. If you have not submitted your own evaluation yet, submit it first.
    {% elif trigger == "approval_due" %}Your approval of the contribution to the "{{ step_name }}" step for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} is due on {{ due_at|datetime_tz }} — in {{ days_before }} day{{ days_before|pluralize }}. Please approve it or return it with your comments.
    {% elif trigger == "contribution_approved" %}Your contribution to the "{{ step_name }}" step for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} has been approved by everyone asked to approve it.
    {% elif trigger == "review_closed" %}The "{{ step_name }}" step for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} has been completed without your review, so there is nothing left for you to submit. Thank you for your time.
    {% endif %}{% if project_url %}
    The project granted to it is "{{ project_name }}":
    {{ project_url }}
    {% endif %}
    You can view the {% if names_calls %}proposal{% else %}access request{% endif %} here:
    {{ proposal_url }}

    This is an automated message from the {{ site_name }}. Please do not reply to this email.

```

=== "proposal/workflow_step_event_message.html"

```txt

    <html>
    <head>
        <meta charset="UTF-8">
    </head>
    <body>
        <p>Dear {% if is_applicant %}applicant{% else %}colleague{% endif %},</p>

        <p>
        {% if trigger == "deadline_approaching" %}
            The "{{ step_name }}" step for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} is due on {{ deadline|datetime_tz }} — in {{ days_before }} day{{ days_before|pluralize }}.
            {% if is_applicant %}Please respond before the deadline.{% else %}Please complete the step or follow up before it expires.{% endif %}
        {% elif trigger == "step_started" %}
            The "{{ step_name }}" step has started for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %}.
            {% if deadline %}It is due on {{ deadline|datetime_tz }}.{% endif %}
        {% elif trigger == "step_completed" %}
            The "{{ step_name }}" step has been completed for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %}.
            {% if outcome %}Outcome: {{ outcome }}.{% endif %}
            {% if outcome_reason %}<br>Reason: {{ outcome_reason }}{% endif %}
        {% elif trigger == "step_rejected" %}
            {% if names_calls %}Proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}Access request "{{ proposal_name }}"{% endif %} was rejected at the "{{ step_name }}" step.
            {% if outcome_reason %}<br>Reason: {{ outcome_reason }}{% endif %}
        {% elif trigger == "step_expired" %}
            The "{{ step_name }}" step for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} has expired without being completed.
            {% if not is_applicant %}Please follow up so the workflow can continue.{% endif %}
        {% elif trigger == "changes_requested" %}
            Changes have been requested at the "{{ step_name }}" step to {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %}.
            {% if message %}<br><br>{{ message|linebreaksbr }}{% endif %}
            {% if unlocked_parts %}<br><br>You may now edit: {{ unlocked_parts|join:", " }}.{% endif %}
            {% if due_at %}Please submit the changes by {{ due_at|datetime_tz }}.{% else %}Please submit the changes once they are made.{% endif %}
        {% elif trigger == "changes_submitted" %}
            {% if submitted_requests|length > 1 %}The changes requested at the steps {% for request in submitted_requests %}"{{ request.step_name }}"{% if not forloop.last %}, {% endif %}{% endfor %} have been submitted for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %}. Parts that were open for changes:
            <ul>{% for request in submitted_requests %}<li>{{ request.step_name }}: {{ request.unlocked_parts|join:", " }}</li>{% endfor %}</ul>
            The steps are back with you.{% else %}The changes requested at the "{{ step_name }}" step have been submitted for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %}.{% for request in submitted_requests %} Parts that were open for changes: {{ request.unlocked_parts|join:", " }}.{% endfor %} The step is back with you.{% endif %}
        {% elif trigger == "changes_lapsed" %}
            The changes requested at the "{{ step_name }}" step to {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} were not submitted by their due date. The step is back with you.
        {% elif trigger == "contribution_reopened" %}
            Your contribution to the "{{ step_name }}" step for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} has been reopened. Please revise and submit it again{% if due_at %} by {{ due_at|datetime_tz }}{% endif %}.
            {% if message %}<br><br>{{ message|linebreaksbr }}{% endif %}
        {% elif trigger == "contribution_submitted" %}
            A contribution to the "{{ step_name }}" step for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} has been submitted.{% if counts %} {{ counts.submitted }} of {{ counts.expected }} submitted so far.{% endif %}
        {% elif trigger == "contribution_declined" %}
            A contribution to the "{{ step_name }}" step for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} has been declined by its contributor. Someone else may need to take it on.
        {% elif trigger == "approval_requested" %}
            The contribution to the "{{ step_name }}" step for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} has been submitted and awaits your approval. Please read it, then approve it or return it with your comments{% if due_at %} by {{ due_at|datetime_tz }}{% endif %}. If you have not submitted your own evaluation yet, submit it first.
        {% elif trigger == "approval_due" %}
            Your approval of the contribution to the "{{ step_name }}" step for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} is due on {{ due_at|datetime_tz }} — in {{ days_before }} day{{ days_before|pluralize }}. Please approve it or return it with your comments.
        {% elif trigger == "contribution_approved" %}
            Your contribution to the "{{ step_name }}" step for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} has been approved by everyone asked to approve it.
        {% elif trigger == "review_closed" %}
            The "{{ step_name }}" step for {% if names_calls %}proposal "{{ proposal_name }}" (call "{{ call_name }}", round "{{ round_name }}"){% else %}access request "{{ proposal_name }}"{% endif %} has been completed without your review, so there is nothing left for you to submit. Thank you for your time.
        {% endif %}
        </p>

        {% if project_url %}
        <p>
            The project granted to it is "{{ project_name }}":<br>
            <a href="{{ project_url }}">{{ project_url }}</a>
        </p>
        {% endif %}

        <p>
            You can view the {% if names_calls %}proposal{% else %}access request{% endif %} here:<br>
            <a href="{{ proposal_url }}">{{ proposal_url }}</a>
        </p>

        <p>
            This is an automated message from the {{ site_name }}. Please do not reply to this email.
        </p>
    </body>
    </html>

```

## WALDUR_CORE.ONBOARDING

### onboarding.customer_created_automatically

Sent to every address in ONBOARDING_NOTIFICATION_EMAILS when an organization is created after passing automatic validation against a business register, with no staff review. Contains only the register's name and a link to the organization, no applicant or organization details.

#### Templates

=== "onboarding/customer_created_automatically_subject.txt"

```txt

    New organization created through automatic onboarding

```

=== "onboarding/customer_created_automatically_message.txt"

```txt

    Hello,

    A new organization has been created on {{ site_name }}. It passed automatic validation, so it was not reviewed by staff.

    Validated by: {{ validation_method }}
    Created on: {{ created_at }}

    View the organization: {{ organization_url }}

    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "onboarding/customer_created_automatically_message.html"

```txt

    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>New Organization Created</title>
    </head>
    <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333; max-width: 600px; margin: 0 auto; padding: 20px;">
        <p>Hello,</p>

        <p>A new organization has been created on {{ site_name }}. It passed automatic validation, so it was not reviewed by staff.</p>

        <div style="background-color: #f5f5f5; border-left: 4px solid #007bff; padding: 15px; margin: 20px 0;">
            <p style="margin: 5px 0;"><strong>Validated by:</strong> {{ validation_method }}</p>
            <p style="margin: 5px 0;"><strong>Created on:</strong> {{ created_at }}</p>
        </div>

        <p>
            <a href="{{ organization_url }}">View the organization</a>
        </p>

        <p><em>This is an automated message from {{ site_name }}. Please do not reply to this email.</em></p>

    </body>
    </html>

```

### onboarding.justification_review_notification

Notifies users when their onboarding justification has been reviewed.

#### Templates

=== "onboarding/justification_review_notification_subject.txt"

```txt

    Update on your organization onboarding application

```

=== "onboarding/justification_review_notification_message.txt"

```txt

    Dear {{ user_full_name }},

    The review of your organization onboarding application has now been completed.

    Organization: {{ organization_name }}
    Submitted on: {{ created_at }}

    You can view the outcome and any related details by signing in to your dashboard.

    If the application was not approved, it will remain available in your dashboard for 30 days, after which it will be automatically removed.

    View details: {{ link_to_homeport_dashboard }}

    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "onboarding/justification_review_notification_message.html"

```txt

    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Organization Onboarding Application Review</title>
    </head>
    <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333; max-width: 600px; margin: 0 auto; padding: 20px;">
        <p>Dear <strong>{{ user_full_name }}</strong>,</p>

        <p>The review of your organization onboarding application has now been completed.</p>

        <div style="background-color: #f5f5f5; border-left: 4px solid #007bff; padding: 15px; margin: 20px 0;">
            <p style="margin: 5px 0;"><strong>Organization:</strong> {{ organization_name }}</p>
            <p style="margin: 5px 0;"><strong>Submitted on:</strong> {{ created_at }}</p>
        </div>

        <p>You can view the outcome and any related details by signing in to your dashboard.</p>

        <p style="background-color: #fff3cd; border-left: 4px solid #ffc107; padding: 10px; margin: 20px 0;">
            <strong>Note:</strong> If the application was not approved, it will remain available in your dashboard for 30 days, after which it will be automatically removed.
        </p>

        <p>
            <a href="{{ link_to_homeport_dashboard }}">View Details</a>
        </p>

        <p><em>This is an automated message from {{ site_name }}. Please do not reply to this email.</em></p>

    </body>
    </html>

```

### onboarding.justification_submitted

Sent to every address in ONBOARDING_NOTIFICATION_EMAILS when a user submits an onboarding justification for manual review. Contains only a link to the review page, no applicant or organization details.

#### Templates

=== "onboarding/justification_submitted_subject.txt"

```txt

    New organization onboarding application awaits review

```

=== "onboarding/justification_submitted_message.txt"

```txt

    Hello,

    A new organization onboarding application has been submitted on {{ site_name }} and awaits manual review.

    Submitted on: {{ created_at }}

    Review the application: {{ review_url }}

    This is an automated message from {{ site_name }}. Please do not reply to this email.

```

=== "onboarding/justification_submitted_message.html"

```txt

    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>New Organization Onboarding Application</title>
    </head>
    <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333; max-width: 600px; margin: 0 auto; padding: 20px;">
        <p>Hello,</p>

        <p>A new organization onboarding application has been submitted on {{ site_name }} and awaits manual review.</p>

        <div style="background-color: #f5f5f5; border-left: 4px solid #007bff; padding: 15px; margin: 20px 0;">
            <p style="margin: 5px 0;"><strong>Submitted on:</strong> {{ created_at }}</p>
        </div>

        <p>
            <a href="{{ review_url }}">Review the application</a>
        </p>

        <p><em>This is an automated message from {{ site_name }}. Please do not reply to this email.</em></p>

    </body>
    </html>

```

## WALDUR_CORE.USER_ACTIONS

### user_actions.notification_digest

A daily digest notification sent to users with pending actions.

#### Templates

=== "user_actions/notification_digest_subject.txt"

```txt

    [{{ site_name }}] User Action Digest: {{ action_count }} pending actions

```

=== "user_actions/notification_digest_message.txt"

```txt

    Hello {{ user.full_name }},

    You have {{ action_count }} pending actions that require your attention.
    {% if high_urgency_count > 0 %}
    Warning: {{ high_urgency_count }} of these actions are marked as HIGH URGENCY.
    {% endif %}

    Please acknowledge or resolve these actions here:
    {{ actions_url }}

    Sincerely,
    The {{ site_name }} Team

```

=== "user_actions/notification_digest_message.html"

```txt

    <p>Hello {{ user.full_name }},</p>

    <p>You have <strong>{{ action_count }}</strong> pending actions that require your attention.</p>
    {% if high_urgency_count > 0 %}
    <p style="color: red; font-weight: bold;">Warning: {{ high_urgency_count }} of these actions are marked as HIGH URGENCY.</p>
    {% endif %}

    <p>Please acknowledge or resolve these actions here:<br/>
    <a href="{{ actions_url }}">{{ actions_url }}</a></p>

```

## WALDUR_OPENPORTAL

### openportal.managed_project_rejected

Sent to Project admins and Project managers when their resource allocation request is rejected.

#### Templates

=== "openportal/managed_project_rejected_subject.txt"

```txt

    Resource allocation request for {{ project_name }} has been rejected

```

=== "openportal/managed_project_rejected_message.txt"

```txt

    Dear {% if recipient_first_name %}{{ recipient_first_name }}{% else %}user{% endif %},

    This message is from your {{ site_name }} self-service portal. {{ reviewer_organization|default:reviewer_full_name }} has rejected the resource allocation request for project {{ project_name }}.

    {% if review_comment %}Rejection reason: {{ review_comment }}

    {% endif %}Please contact your Resource Allocator for details: {{ reviewer_email }}

    Best regards,
    {{ reviewer_full_name }}
    {% if reviewer_organization %}{{ reviewer_organization }}
    {% endif %}{{ reviewer_email }}

```

=== "openportal/managed_project_rejected_message.html"

```txt

    <html lang="en">
    <head><meta charset="UTF-8"><title>Resource allocation request rejected</title></head>
    <body>
    <p>Dear {% if recipient_first_name %}{{ recipient_first_name }}{% else %}user{% endif %},</p>
    <p>This message is from your <strong>{{ site_name }}</strong> self-service portal. <strong>{{ reviewer_organization|default:reviewer_full_name }}</strong> has rejected the resource allocation request for project <strong>{{ project_name }}</strong>.</p>
    {% if review_comment %}<p>Rejection reason: {{ review_comment }}</p>{% endif %}
    <p>Please contact your Resource Allocator for details: <a href="mailto:{{ reviewer_email }}">{{ reviewer_email }}</a></p>
    <p>Best regards,<br>{{ reviewer_full_name }}<br>{% if reviewer_organization %}{{ reviewer_organization }}<br>{% endif %}{{ reviewer_email }}</p>
    </body>
    </html>

```

### openportal.project_usage_update

A regular update sent to every member of a project with a project credit and active OpenPortal allocations: the node hours used and remaining, when the project ends and when its data is deleted after any grace period. How often is set per project (every 14 days by default).

#### Templates

=== "openportal/project_usage_update_subject.txt"

```txt

    {{ site_name }} project status update - {{ today|date:"j F Y" }}

```

=== "openportal/project_usage_update_message.txt"

```txt

    Here is your regular update for your {{ site_name }} project "{{ project_name }}".

    To date, {{ total_spend }} node hours have been used, leaving {{ remaining }} remaining to consume before the end of your project.
    {% if end_date %}
    All node hours must be consumed before {{ end_date|date:"j F Y" }}, which is {% if days_until_end <= 0 %}today{% elif days_until_end == 1 %}tomorrow{% else %}in {{ days_until_end }} days time{% endif %}.
    {% if grace_period_days %}
    After your project ends there is a grace period of {{ grace_period_days }} days to copy back your data. All remaining data will be deleted on {{ deletion_date|date:"j F Y" }}, so you must copy back all data before then.
    {% else %}
    You must copy back all data before this date. You won't be able to log in after your project ends and all remaining data will be deleted.
    {% endif %}{% endif %}
    For more detail, view your project at {{ project_url }}
    {% if docs_url %}
    For more information, read the documentation at {{ docs_url }}
    {% endif %}{% if support_url %}
    If you have any queries, please raise a ticket at {{ support_url }}
    {% endif %}
    We will send you an update every {{ update_frequency }}. If you want to change the frequency of these updates, please ask the project PI to raise a request{% if support_url %} at {{ support_url }}{% endif %}.

```

=== "openportal/project_usage_update_message.html"

```txt

    <html lang="en">
    <head><meta charset="UTF-8"><title>{{ site_name }} project status update</title></head>
    <body>
    <p>Here is your regular update for your <strong>{{ site_name }}</strong> project <strong>{{ project_name }}</strong>.</p>
    <p>To date, <strong>{{ total_spend }}</strong> node hours have been used, leaving <strong>{{ remaining }}</strong> remaining to consume before the end of your project.</p>
    {% if end_date %}
    <p>All node hours must be consumed before <strong>{{ end_date|date:"j F Y" }}</strong>, which is {% if days_until_end <= 0 %}today{% elif days_until_end == 1 %}tomorrow{% else %}in {{ days_until_end }} days time{% endif %}.</p>
    {% if grace_period_days %}
    <p>After your project ends there is a grace period of {{ grace_period_days }} days to copy back your data. <strong>All remaining data will be deleted on {{ deletion_date|date:"j F Y" }}</strong>, so you must copy back all data before then.</p>
    {% else %}
    <p>You must copy back all data before this date. You won't be able to log in after your project ends and <strong>all remaining data will be deleted</strong>.</p>
    {% endif %}
    {% endif %}
    <p>For more detail, <a href="{{ project_url }}">view your project</a>.</p>
    {% if docs_url %}<p>For more information, read the <a href="{{ docs_url }}">documentation</a>.</p>{% endif %}
    {% if support_url %}<p>If you have any queries, please <a href="{{ support_url }}">raise a ticket</a>.</p>{% endif %}
    <p>We will send you an update every {{ update_frequency }}. If you want to change the frequency of these updates, please ask the project PI to raise a request{% if support_url %} at <a href="{{ support_url }}">{{ support_url }}</a>{% endif %}.</p>
    </body>
    </html>

```

## WALDUR_CORE.CORE

### core.version_update_available

Sent to every address in VERSION_UPDATE_NOTIFICATION_EMAILS once for every new Waldur release the deployment can be upgraded to.

#### Templates

=== "core/version_update_available_subject.txt"

```txt

    [{{ site_name }}] Upgrade available: Waldur {{ latest_version }}

```

=== "core/version_update_available_message.txt"

```txt

    Hello!

    Waldur {{ latest_version }} is now available.

    Your Waldur installation {{ site_name }} is running version {{ current_version }} and needs to be upgraded. For upgrade instructions, please visit:

    - For Helm-based deployments: {{ helm_upgrade_url }}
    - For Docker Compose deployments: {{ docker_compose_upgrade_url }}

```

=== "core/version_update_available_message.html"

```txt

    <html>
    <head lang="en">
        <meta charset="UTF-8">
        <title>Upgrade available</title>
    </head>
    <body>
    <p>Hello!</p>
    <p>Waldur {{ latest_version }} is now available.</p>
    <p>
        Your Waldur installation <strong>{{ site_name }}</strong> is running version
        {{ current_version }} and needs to be upgraded. For upgrade instructions, please visit:
    </p>
    <ul>
        <li><a href="{{ helm_upgrade_url }}">For Helm-based deployments</a></li>
        <li><a href="{{ docker_compose_upgrade_url }}">For Docker Compose deployments</a></li>
    </ul>
    </body>
    </html>

```

## WALDUR_MASTERMIND.MATRIX_CHAT

### matrix_chat.chat_digest

One mail per person listing the team chats with unread mentions or messages, at most every 4 hours. Sent only to people who turned chat email on themselves.

#### Templates

=== "matrix_chat/chat_digest_subject.txt"

```txt

    {% load i18n %}{% if subject_kind == "mention" %}{% blocktrans %}{{ subject_sender }} mentioned you in {{ subject_project }}{% endblocktrans %}{% elif subject_kind == "room_mention" %}{% blocktrans %}{{ subject_sender }} notified everyone in {{ subject_project }}{% endblocktrans %}{% elif subject_kind == "new_chat" %}{% blocktrans %}You were added to the team chat of {{ subject_project }}{% endblocktrans %}{% elif subject_kind == "unread" %}{% blocktrans %}Unread chat messages in {{ subject_project }}{% endblocktrans %}{% else %}{% blocktrans %}You have chat messages in {{ room_count }} projects{% endblocktrans %}{% endif %}

```

=== "matrix_chat/chat_digest_message.txt"

```txt

    {% load i18n %}{% if user.full_name %}{% blocktrans with name=user.full_name %}Hello {{ name }},{% endblocktrans %}{% else %}{% trans "Hello," %}{% endif %}

    {% blocktrans %}Here is what is waiting for you in your team chats on {{ site_name }}:{% endblocktrans %}

    {% for room in rooms %}- {{ room.project_name }} ({{ room.customer_name }}): {% if room.is_new_chat %}{% trans "you were added to this chat" %}{% if room.unread_count %}; {% endif %}{% endif %}{% if room.unread_count %}{% blocktrans count counter=room.unread_count %}{{ counter }} unread message{% plural %}{{ counter }} unread messages{% endblocktrans %}{% if room.senders %} {% if room.other_senders %}{% blocktrans count counter=room.other_senders with names=room.senders|join:", " %}from {{ names }} and {{ counter }} other{% plural %}from {{ names }} and {{ counter }} others{% endblocktrans %}{% else %}{% blocktrans with names=room.senders|join:", " %}from {{ names }}{% endblocktrans %}{% endif %}{% endif %}{% if room.mention_count %}, {% blocktrans count counter=room.mention_count %}{{ counter }} mention{% plural %}{{ counter }} mentions{% endblocktrans %}{% endif %}{% endif %} - {{ room.link }}
    {% endfor %}
    {% blocktrans %}Messages are end-to-end encrypted, so this email can't show them.{% endblocktrans %}
    {% if settings_link %}{% blocktrans %}Notification settings: {{ settings_link }}{% endblocktrans %}
    {% endif %}{% if unsubscribe_link %}{% blocktrans %}Unsubscribe from chat email: {{ unsubscribe_link }}{% endblocktrans %}
    {% endif %}

```

=== "matrix_chat/chat_digest_message.html"

```txt

    {% load i18n %}<!DOCTYPE html>
    <html>
    <body style="font-family: Arial, sans-serif; max-width: 800px; margin: 0 auto; padding: 20px;">
      <p>{% if user.full_name %}{% blocktrans with name=user.full_name %}Hello {{ name }},{% endblocktrans %}{% else %}{% trans "Hello," %}{% endif %}</p>
      <p>{% blocktrans %}Here is what is waiting for you in your team chats on {{ site_name }}:{% endblocktrans %}</p>
      <ul>
      {% for room in rooms %}
        <li><a href="{{ room.link }}">{{ room.project_name }}</a> ({{ room.customer_name }}): {% if room.is_new_chat %}{% trans "you were added to this chat" %}{% if room.unread_count %}; {% endif %}{% endif %}{% if room.unread_count %}{% blocktrans count counter=room.unread_count %}{{ counter }} unread message{% plural %}{{ counter }} unread messages{% endblocktrans %}{% if room.senders %} {% if room.other_senders %}{% blocktrans count counter=room.other_senders with names=room.senders|join:", " %}from {{ names }} and {{ counter }} other{% plural %}from {{ names }} and {{ counter }} others{% endblocktrans %}{% else %}{% blocktrans with names=room.senders|join:", " %}from {{ names }}{% endblocktrans %}{% endif %}{% endif %}{% if room.mention_count %}, {% blocktrans count counter=room.mention_count %}{{ counter }} mention{% plural %}{{ counter }} mentions{% endblocktrans %}{% endif %}{% endif %}</li>
      {% endfor %}
      </ul>
      <p style="color: #666;">{% blocktrans %}Messages are end-to-end encrypted, so this email can't show them.{% endblocktrans %}</p>
      {% if settings_link %}<p style="color: #666;"><a href="{{ settings_link }}">{% trans "Notification settings" %}</a></p>{% endif %}
      {% if unsubscribe_link %}<p style="color: #666;"><a href="{{ unsubscribe_link }}">{% trans "Unsubscribe from chat email" %}</a></p>{% endif %}
    </body>
    </html>

```

## WALDUR_MASTERMIND.FEEDBACK

### feedback.report_closed

Sent to the author of a feedback report when staff close it with a reply.

#### Templates

=== "feedback/report_closed_subject.txt"

```txt

    We replied to your feedback

```

=== "feedback/report_closed_message.txt"

```txt

    Hello,

    Thank you for your feedback:

    {{ report.comment }}

    Our reply:

    {{ report.resolution_message }}

    You can see all the feedback you sent and our replies here: {{ link }}

```

=== "feedback/report_closed_message.html"

```txt

    <p>Hello,</p>
    <p>Thank you for your feedback:</p>
    <blockquote>{{ report.comment|linebreaksbr }}</blockquote>
    <p>Our reply:</p>
    <blockquote>{{ report.resolution_message|linebreaksbr }}</blockquote>
    <p>You can see all the feedback you sent and our replies <a href="{{ link }}">here</a>.</p>

```
