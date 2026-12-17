<template>
	<div class="">
		<div class="grid grid-cols-1 lg:grid-cols-[3fr,2fr]">
			<div v-if="batchDetail.doc" class="py-5 lg:h-[88vh] lg:overflow-y-auto">
				<div class="px-5 pb-5 space-y-5 border-b mb-5">
					<div
						v-if="batchDetail.doc.cancelled"
						data-testid="event-cancelled-settings"
						class="flex flex-col gap-3 rounded-md bg-surface-red-1 px-4 py-3 sm:flex-row sm:items-center sm:justify-between"
					>
						<div>
							<div class="font-medium text-ink-red-4">
								{{ __('This event is cancelled') }}
							</div>
							<div class="text-sm text-ink-gray-7">
								{{
									__(
										'It is unpublished, registration is closed and no reminders are sent. Registered attendees see a cancelled notice.'
									)
								}}
							</div>
						</div>
						<Button class="shrink-0" :label="__('Restore event')" @click="restoreEvent()" />
					</div>
					<div class="flex items-center justify-between mb-4">
						<div class="text-lg text-ink-gray-9 font-semibold">
							{{ __('Details') }}
						</div>
						<Button
							v-if="!batchDetail.doc.cancelled"
							theme="red"
							variant="subtle"
							:label="__('Cancel event')"
							@click="showCancelModal = true"
						/>
					</div>

					<div class="grid grid-cols-1 md:grid-cols-2 gap-5">
						<div class="space-y-5">
							<Switch
								size="sm"
								v-model="batchDetail.doc.published"
								:label="__('Published')"
								:disabled="!!batchDetail.doc.cancelled"
								:description="
									batchDetail.doc.cancelled
										? __('Restore the event before publishing it again.')
										: __('Make the event visible to all users.')
								"
							/>
							<FormControl
								v-model="batchDetail.doc.title"
								:label="__('Title')"
								:required="true"
								class="w-full"
							/>
							<FormControl
								v-model="batchDetail.doc.seat_count"
								:label="__('Seat Count')"
								type="number"
								class="mb-4"
								:placeholder="__('Number of seats available')"
							/>
							<FormControl
								v-model="batchDetail.doc.credit_hours"
								:label="__('CEU Credit Hours')"
								type="number"
								class="mb-4"
								:placeholder="__('e.g. 2.0')"
							/>
						</div>
						<div class="space-y-5">
							<Switch
								size="sm"
								v-model="batchDetail.doc.allow_self_enrollment"
								:label="__('Allow Self Enrollment')"
								:description="
									__('Allow users to enroll in this event on their own.')
								"
							/>
							<FormControl
								v-model="batchDetail.doc.timezone"
								:label="__('Timezone')"
								type="text"
								:placeholder="__('Example: IST (+5:30)')"
								class="mb-4"
								:required="true"
							/>

							<MultiSelect
								v-model="categories"
								doctype="LMS Category"
								:label="__('Categories')"
							/>
						</div>
					</div>
				</div>

				<div class="px-5 pb-5 space-y-5 border-b mb-5">
					<div class="flex items-center justify-between mb-2">
						<div class="text-lg text-ink-gray-9 font-semibold">
							{{ __('Schedule') }}
						</div>
						<Button @click="addEventDay">
							<template #prefix>
								<Plus class="w-4 h-4 stroke-1.5" />
							</template>
							{{ __('Add Day') }}
						</Button>
					</div>
					<div class="text-sm text-ink-gray-6 -mt-1 mb-2">
						{{
							__(
								'One row per day the event runs. Use Add Day for multi-day events.'
							)
						}}
					</div>
					<div
						v-for="(day, idx) in eventDays"
						:key="idx"
						class="grid grid-cols-[1fr,1fr,1fr,auto] gap-3 items-end"
					>
						<FormControl
							v-model="day.date"
							:label="idx === 0 ? __('Date') : ''"
							type="date"
							:required="true"
						/>
						<FormControl
							v-model="day.start_time"
							:label="idx === 0 ? __('Start Time') : ''"
							type="time"
							:required="true"
						/>
						<FormControl
							v-model="day.end_time"
							:label="idx === 0 ? __('End Time') : ''"
							type="time"
							:required="true"
						/>
						<Button
							variant="ghost"
							theme="red"
							:disabled="eventDays.length <= 1"
							@click="removeEventDay(idx)"
						>
							<X class="w-4 h-4 stroke-1.5" />
						</Button>
					</div>
				</div>

				<div class="px-5 pb-5 space-y-5 border-b mb-5">
					<div class="text-lg text-ink-gray-9 font-semibold mb-4">
						{{ __('Certification') }}
					</div>
					<div class="grid grid-cols-1 md:grid-cols-2 gap-5 items-start">
						<div class="flex flex-col space-y-5">
							<Switch
								size="sm"
								v-model="batchDetail.doc.evaluation"
								:label="__('Evaluation')"
								:description="__('Enable evaluations for event participants.')"
							/>
							<FormControl
								v-if="batchDetail.doc.evaluation"
								v-model="batchDetail.doc.evaluation_end_date"
								:label="__('Evaluation End Date')"
								type="date"
								class="mb-4"
							/>
						</div>
						<div class="flex flex-col space-y-5">
							<Switch
								size="sm"
								v-model="batchDetail.doc.certification"
								:label="__('Certification')"
								:description="__('Issue certificates to event participants.')"
							/>
							<template v-if="batchDetail.doc.certification">
								<FormControl
									v-model="batchDetail.doc.credit_verification"
									type="select"
									:options="creditVerificationOptions"
									:label="__('Credit Verification')"
									:description="creditVerificationHelp"
								/>
								<Link
									doctype="LMS Quiz"
									:filters="{ is_survey: 1 }"
									:label="__('Survey Quiz')"
									v-model="batchDetail.doc.survey_quiz"
									:description="
										__(
											'The ungraded course evaluation attendees fill in after the final session. It is never scored.'
										)
									"
								/>
								<Switch
									v-if="batchDetail.doc.credit_verification !== 'Manual'"
									size="sm"
									v-model="requireSurveyForCredit"
									:label="__('Require survey for course credit')"
									:description="requireSurveyHelp"
									:disabled="batchDetail.doc.credit_verification === 'Survey Only'"
								/>
								<Link
									v-if="batchDetail.doc.credit_verification === 'Online Quiz'"
									doctype="LMS Quiz"
									:filters="{ is_survey: 0 }"
									:label="__('Credit Quiz')"
									v-model="batchDetail.doc.credit_quiz"
									:description="
										__(
											'Attendees must pass this quiz on the event page after the final session. Its passing percentage and attempt limit apply.'
										)
									"
									:onCreate="
										(value, close) => {
											if (close) close()
											router.push({ name: 'QuizForm', params: { quizID: 'new' } })
										}
									"
								/>
								<FormControl
									v-if="batchDetail.doc.credit_verification === 'In-Person Quiz'"
									v-model="batchDetail.doc.credit_passing_percentage"
									:label="__('Passing Percentage')"
									type="number"
									:description="
										__(
											'Scores you record from the Dashboard at or above this count as a pass.'
										)
									"
								/>
								<div>
									<MultiSelect
										v-model="certificateSigners"
										doctype="User"
										:label="__('Certificate Signers')"
										url="lms.lms.api.search_users_by_role"
										:searchParams="{
											roles: JSON.stringify(['Moderator', 'LMS Student']),
										}"
										:validate="() => certificateSigners.length < 2"
										:errorMessage="
											() =>
												__(
													'An event can have at most 2 certificate signers (one per discipline).'
												)
										"
									/>
									<div class="mt-1.5 text-xs text-ink-gray-5">
										{{
											__(
												'Up to two signatures, one per discipline. Leave blank to sign with the first two instructors.'
											)
										}}
									</div>
									<SignerCredentials :signers="certificateSigners" />
									<router-link
										v-if="batchDetail.doc?.name"
										:to="{
											name: 'EventCertificatePreview',
											params: { eventName: batchDetail.doc.name },
										}"
										target="_blank"
										class="mt-2 inline-block text-xs text-ink-gray-7 underline"
									>
										{{ __('Preview sample certificate (reflects the last saved settings)') }}
									</router-link>
								</div>
								<Switch
									size="sm"
									v-model="batchDetail.doc.show_signer_credentials"
									:label="__('Show Signer Credentials')"
									:description="
										__(
											'Print the credentials from each signer profile after their name on the certificate.'
										)
									"
								/>
							</template>
						</div>
					</div>
				</div>

				<div class="px-5 pb-5 space-y-5 border-b mb-5">
					<div class="grid grid-cols-2 gap-5">
						<MultiSelect
							v-model="instructors"
							doctype="User"
							:label="__('Instructors')"
							:required="true"
							:onCreate="() => (showMemberModal = true)"
							url="lms.lms.api.search_users_by_role"
							:searchParams="{ roles: JSON.stringify(['Moderator', 'LMS Student']) }"
						/>
						<FormControl
							v-model="batchDetail.doc.description"
							:label="__('Short Description')"
							type="textarea"
							:rows="4"
							:placeholder="__('Short description of the event')"
							:required="true"
						/>
					</div>
					<div>
						<label class="block text-sm text-ink-gray-5 mb-2">
							{{ __('Event Details') }}
							<span class="text-ink-red-3">*</span>
						</label>
						<TextEditor
							:content="batchDetail.doc.event_details"
							@change="(val) => (batchDetail.doc.event_details = val)"
							:editable="true"
							:fixedMenu="true"
							editorClass="prose-sm max-w-none border-b border-x bg-surface-gray-2 rounded-b-md py-1 px-2 min-h-[7rem] max-h-[16rem] overflow-y-scroll mb-4"
						/>
					</div>
				</div>

				<div class="px-5 pb-5 space-y-5 border-b mb-5">
					<div class="grid grid-cols-1 md:grid-cols-2 gap-5">
						<div class="space-y-5">
							<FormControl
								v-model="batchDetail.doc.event_type"
								type="select"
								:options="eventTypeOptions"
								:label="__('Event Type')"
								class="mb-4"
							/>
							<FormControl
								v-if="batchDetail.doc.event_type === 'In-Person'"
								v-model="batchDetail.doc.venue"
								:label="__('Venue / Location')"
								type="textarea"
								:rows="2"
								class="mb-4"
								:placeholder="__('Address or venue name')"
							/>
							<FormControl
								v-model="batchDetail.doc.medium"
								type="select"
								:options="mediumOptions"
								:label="__('Medium')"
								class="mb-4"
							/>
							<Link
								ref="emailTemplateLinkRef"
								doctype="Email Template"
								:label="__('Enrollment Confirmation Email Template')"
								v-model="batchDetail.doc.confirmation_email_template"
								:onCreate="
									(value, close) => {
										if (close) close()
										showEmailTemplateModal = true
									}
								"
							/>
						</div>
						<Uploader
							v-model="batchDetail.doc.video_link"
							:label="__('Preview Video')"
							type="video"
							:required="false"
						/>
					</div>
				</div>

				<div class="px-5 pb-5 space-y-5 border-b mb-5">
					<div class="text-lg text-ink-gray-9 font-semibold">
						{{ __('Mailchimp Audience') }}
					</div>
					<div class="text-sm text-ink-gray-6">
						{{
							__(
								'Where people who sign up are added. Only those who opted in to the newsletter are subscribed. Leave both unticked to choose automatically.'
							)
						}}
					</div>
					<div class="flex flex-col space-y-3" data-testid="mailchimp-audience">
						<FormControl
							v-model="batchDetail.doc.mailchimp_ceu"
							type="checkbox"
							:label="__('CEU / Provider audience')"
						/>
						<FormControl
							v-model="batchDetail.doc.mailchimp_parents"
							type="checkbox"
							:label="__('Parents audience')"
						/>
					</div>
				</div>

				<div class="px-5 pb-5 space-y-5 border-b mb-5">
					<div class="text-lg text-ink-gray-9 font-semibold mb-4">
						{{ __('Conferencing') }}
					</div>
					<div class="grid grid-cols-1 md:grid-cols-2 gap-5">
						<FormControl
							v-model="batchDetail.doc.zoom_link"
							:label="__('Webinar Join Link')"
							type="url"
							:placeholder="__('https://zoom.us/j/...')"
							:description="
								__(
									'Paste the Zoom join URL. Enrolled attendees will see a Join Webinar button on the event page.'
								)
							"
						/>
					</div>
					<div class="grid grid-cols-1 md:grid-cols-2 gap-5">
						<FormControl
							v-model="batchDetail.doc.conferencing_provider"
							type="select"
							:options="conferencingOptions"
							:label="__('Conferencing Provider (advanced)')"
						/>
						<Link
							v-if="batchDetail.doc.conferencing_provider === 'Zoom'"
							doctype="LMS Zoom Settings"
							:label="__('Zoom Account')"
							v-model="batchDetail.doc.zoom_account"
							:onCreate="
								(value, close) => {
									openSettings('Zoom Accounts', close)
								}
							"
						/>
						<Link
							v-if="batchDetail.doc.conferencing_provider === 'Google Meet'"
							doctype="LMS Google Meet Settings"
							:label="__('Google Meet Account')"
							v-model="batchDetail.doc.google_meet_account"
							:onCreate="
								(value, close) => {
									openSettings('Google Meet Accounts', close)
								}
							"
						/>
					</div>
				</div>

				<div class="px-5 pb-5 space-y-5 border-b mb-5">
					<div class="text-lg text-ink-gray-9 font-semibold">
						{{ __('Pricing') }}
					</div>
					<Switch
						size="sm"
						v-model="batchDetail.doc.paid_event"
						:label="__('Paid Event')"
						:description="__('Charge a fee for event enrollment.')"
					/>
					<div
						v-if="batchDetail.doc.paid_event"
						class="grid grid-cols-1 md:grid-cols-2 gap-5"
					>
						<FormControl
							v-model.number="batchDetail.doc.amount"
							:label="__('Amount (USD)')"
							type="number"
							min="0"
							step="0.01"
						/>
					</div>
					<div
						v-if="batchDetail.doc.paid_event"
						class="border-t pt-4 mt-2"
					>
						<div class="text-sm font-semibold text-ink-gray-9 mb-1">
							{{ __('Early Bird') }}
						</div>
						<div class="text-xs text-ink-gray-6 mb-3">
							{{
								__(
									'Optional discount applied automatically when purchased on or before the deadline. Leave both fields blank to disable.'
								)
							}}
						</div>
						<div class="grid grid-cols-1 md:grid-cols-2 gap-5">
							<FormControl
								:modelValue="earlyBirdAmountDisplay"
								@update:modelValue="updateEarlyBirdAmount"
								:label="__('Early Bird Amount (USD)')"
								type="number"
								min="0"
								step="0.01"
								:placeholder="__('e.g. 75')"
							/>
							<FormControl
								v-model="batchDetail.doc.early_bird_deadline"
								:label="__('Deadline')"
								type="date"
							/>
						</div>
					</div>
					<div
						v-if="batchDetail.doc.paid_event"
						class="border-t pt-4 mt-2"
					>
						<div class="text-sm font-semibold text-ink-gray-9 mb-1">
							{{ __('Upsell Course') }}
						</div>
						<div class="text-xs text-ink-gray-6 mb-3">
							{{
								__(
									'Offered to people registering for this event at the upsell discount. If you add more than one, the first course they do not already own is offered.'
								)
							}}
						</div>
						<div class="grid grid-cols-1 md:grid-cols-2 gap-5">
							<MultiSelect
								v-model="relatedCourses"
								doctype="LMS Course"
								:label="__('Related Courses')"
							/>
						</div>
					</div>
				</div>

				<div class="px-5 pb-5 space-y-5">
					<div class="text-lg text-ink-gray-9 font-semibold">
						{{ __('Meta Tags') }}
					</div>
					<div class="grid grid-cols-1 md:grid-cols-2 gap-5">
						<FormControl
							v-model="meta.description"
							:label="__('Meta Description')"
							type="textarea"
							:rows="4"
						/>
						<FormControl
							v-model="meta.keywords"
							:label="__('Meta Keywords')"
							type="textarea"
							:rows="4"
							:placeholder="__('Comma separated keywords')"
						/>
						<Uploader
							v-model="batchDetail.doc.meta_image"
							:label="__('Meta Image')"
							type="image"
							:required="false"
						/>
					</div>
				</div>
			</div>
		</div>
	</div>
	<NewMemberModal
		v-model="showMemberModal"
		:defaultRoles="['moderator']"
		@created="onInstructorCreated"
	/>
	<EmailTemplateModal
		v-model="showEmailTemplateModal"
		v-model:emailTemplates="emailTemplates"
		templateID="new"
		@created="onEmailTemplateCreated"
	/>
	<CancelEventModal
		v-if="props.batch.data?.name"
		v-model="showCancelModal"
		:event="props.batch.data.name"
		@cancelled="reloadAfterCancellationChange"
	/>
</template>
<script setup>
import {
	computed,
	getCurrentInstance,
	inject,
	onMounted,
	onBeforeUnmount,
	reactive,
	ref,
	toRaw,
	watch,
	nextTick,
} from 'vue'
import {
	Button,
	FormControl,
	Switch,
	TextEditor,
	createDocumentResource,
	toast,
	call,
	createListResource,
} from 'frappe-ui'
import { Plus, X } from 'lucide-vue-next'
import {
	getMetaInfo,
	openSettings,
	sanitizeHTML,
	updateMetaInfo,
} from '@/utils'
import { useRouter } from 'vue-router'
import { useTelemetry } from 'frappe-ui/frappe'
import Uploader from '@/components/Controls/Uploader.vue'
import MultiSelect from '@/components/Controls/MultiSelect.vue'
import Link from '@/components/Controls/Link.vue'
import NewMemberModal from '@/components/Modals/NewMemberModal.vue'
import EmailTemplateModal from '@/components/Modals/EmailTemplateModal.vue'
import SignerCredentials from '@/components/SignerCredentials.vue'
import CancelEventModal from '@/pages/Events/components/CancelEventModal.vue'

const router = useRouter()
const user = inject('$user')
const instructors = ref([])
const categories = ref([])
const relatedCourses = ref([])
const certificateSigners = ref([])
const eventDays = ref([])
const app = getCurrentInstance()

// Render 0 / null as an empty input so "leave blank to disable" matches what the
// user sees. The DB column still defaults to 0 — backend treats <= 0 as not-set.
const earlyBirdAmountDisplay = computed(() => {
	const v = batchDetail.doc?.early_bird_amount
	return v && Number(v) > 0 ? v : ''
})
const updateEarlyBirdAmount = (val) => {
	if (!batchDetail.doc) return
	const num = Number(val)
	batchDetail.doc.early_bird_amount = val === '' || isNaN(num) ? 0 : num
}
const { capture } = useTelemetry()
const { $dialog } = app.appContext.config.globalProperties
const isDirty = ref(false)
const originalDoc = ref(null)
const showMemberModal = ref(false)
const showEmailTemplateModal = ref(false)
const emailTemplateLinkRef = ref(null)

const emailTemplates = createListResource({
	doctype: 'Email Template',
	fields: ['name', 'subject', 'use_html', 'response', 'response_html'],
	auto: true,
	orderBy: 'modified desc',
	cache: 'email-templates',
})

const onEmailTemplateCreated = (name) => {
	batchDetail.doc.confirmation_email_template = name
	emailTemplateLinkRef.value?.reload()
}

const onInstructorCreated = (user) => {
	instructors.value = [...instructors.value, user.name]
}

const addEventDay = () => {
	const last = eventDays.value[eventDays.value.length - 1]
	eventDays.value.push({
		date: last?.date || batchDetail.doc?.start_date || null,
		start_time: last?.start_time || batchDetail.doc?.start_time || null,
		end_time: last?.end_time || batchDetail.doc?.end_time || null,
	})
}

const removeEventDay = (idx) => {
	if (eventDays.value.length <= 1) return
	eventDays.value.splice(idx, 1)
}

const meta = reactive({
	description: '',
	keywords: '',
})

const props = defineProps({
	batch: {
		type: Object,
		required: true,
	},
})

onMounted(() => {
	if (!user.data) window.location.href = '/login'
	window.addEventListener('keydown', keyboardShortcut)
})

const keyboardShortcut = (e) => {
	if (
		e.key === 's' &&
		(e.ctrlKey || e.metaKey) &&
		!e.target.classList.contains('ProseMirror')
	) {
		submitEvent()
		e.preventDefault()
	}
}

onBeforeUnmount(() => {
	window.removeEventListener('keydown', keyboardShortcut)
})

const batchDetail = createDocumentResource({
	doctype: 'LMS Event',
	name: props.batch.data?.name,
	auto: true,
})

watch(
	() => batchDetail.doc,
	() => {
		if (!batchDetail.doc) return

		if (originalDoc.value) {
			isDirty.value =
				JSON.stringify(batchDetail.doc) !== JSON.stringify(originalDoc.value)
		}

		updateBatchData()
		getMetaInfo('events', batchDetail.doc?.name, meta)
	},
	{ deep: true }
)

const updateBatchData = () => {
	Object.keys(batchDetail.doc).forEach((key) => {
		if (key == 'instructors') {
			instructors.value = []
			batchDetail.doc.instructors.forEach((instructor) => {
				instructors.value.push(instructor.instructor)
			})
		} else if (key == 'related_courses') {
			relatedCourses.value = (batchDetail.doc.related_courses || []).map(
				(row) => row.course
			)
		} else if (key == 'certificate_signers') {
			certificateSigners.value = (batchDetail.doc.certificate_signers || []).map(
				(row) => row.signer
			)
		} else if (key == 'categories') {
			categories.value = (batchDetail.doc.categories || []).map(
				(row) => row.category
			)
		} else if (key == 'event_days') {
			eventDays.value = (batchDetail.doc.event_days || []).map((row) => ({
				date: row.date,
				start_time: formatTime(row.start_time),
				end_time: formatTime(row.end_time),
			}))
		} else if (['start_time', 'end_time'].includes(key)) {
			batchDetail.doc[key] = formatTime(batchDetail.doc[key])
		}
	})
	if (!eventDays.value.length) {
		eventDays.value = [
			{
				date: batchDetail.doc.start_date,
				start_time: batchDetail.doc.start_time,
				end_time: batchDetail.doc.end_time,
			},
		]
	}
	// Events created before credit verification existed store NULL; the
	// backend treats that as Survey Only, so show it that way.
	if (!batchDetail.doc.credit_verification) {
		batchDetail.doc.credit_verification = 'Survey Only'
	}
	if (
		batchDetail.doc.credit_passing_percentage === null ||
		batchDetail.doc.credit_passing_percentage === undefined
	) {
		batchDetail.doc.credit_passing_percentage = 80
	}
	let checkboxes = [
		'published',
		'paid_event',
		'allow_self_enrollment',
		'certification',
		'evaluation',
		'show_signer_credentials',
		'require_survey_for_credit',
		'mailchimp_ceu',
		'mailchimp_parents',
	]
	for (let idx in checkboxes) {
		let key = checkboxes[idx]
		batchDetail.doc[key] = batchDetail.doc[key] ? true : false
	}
	originalDoc.value = structuredClone(toRaw(batchDetail.doc))
}

const formatTime = (timeStr) => {
	if (!timeStr) return timeStr
	let [hours, minutes, seconds] = timeStr.split(':')
	hours = hours.length == 1 ? '0' + hours : hours
	return `${hours}:${minutes}`
}

const validateFields = () => {
	Object.keys(batchDetail.doc).forEach((key) => {
		if (typeof batchDetail.doc[key] === 'string') {
			batchDetail.doc[key] = sanitizeHTML(batchDetail.doc[key])
		}
	})
}

const submitEvent = () => {
	validateFields()
	updateEvent()
}

const updateEvent = () => {
	const payload = {
		...batchDetail.doc,
		instructors: instructors.value.map((instructor) => ({
			instructor: instructor,
		})),
		categories: categories.value.map((category) => ({ category })),
		related_courses: relatedCourses.value.map((course) => ({ course })),
		certificate_signers: certificateSigners.value.map((signer) => ({ signer })),
		event_days: eventDays.value.map((day) => ({
			date: day.date,
			start_time: day.start_time,
			end_time: day.end_time,
		})),
	}
	// Currency is USD-only; the form hides the selector. Always send USD.
	if (payload.paid_event) {
		payload.currency = 'USD'
	}
	batchDetail.setValue.submit(
		payload,
		{
			onSuccess(data) {
				updateMetaInfo('events', data.name, meta)
				toast.success(__('Event updated successfully'))
				nextTick(() => {
					originalDoc.value = structuredClone(data)
					isDirty.value = false
				})
			},
			onError(err) {
				toast.error(err.messages?.[0] || err)
				console.error(err)
			},
		}
	)
}

const showCancelModal = ref(false)

const reloadAfterCancellationChange = () => {
	batchDetail.reload()
	props.batch.reload()
}

const restoreEvent = () => {
	$dialog({
		title: __('Restore this event?'),
		message: __(
			'The cancelled notice is removed. The event stays unpublished until you publish it again, and nobody is emailed.'
		),
		actions: [
			{
				label: __('Restore event'),
				variant: 'solid',
				onClick({ close }) {
					return call('lms.lms.event_cancel.restore_event', {
						event: props.batch.data.name,
					})
						.then(() => {
							close()
							toast.success(__('Event restored. It is still unpublished.'))
							reloadAfterCancellationChange()
						})
						.catch((error) => {
							close()
							toast.error(
								error?.messages?.[0] || __('This event could not be restored.')
							)
						})
				},
			},
		],
	})
}

const deleteEvent = () => {
	$dialog({
		title: __('Delete this event?'),
		message: __(
			'This permanently deletes the event, its materials and its discussions. Events that have registrations, payments or certificates cannot be deleted. Cancel those instead.'
		),
		actions: [
			{
				label: __('Delete'),
				theme: 'red',
				variant: 'solid',
				onClick({ close }) {
					return trashEvent(close)
				},
			},
		],
	})
}

const trashEvent = (close) => {
	return call('lms.lms.api.delete_event', {
		event: props.batch.data.name,
	})
		.then(() => {
			toast.success(__('Event deleted successfully'))
			close()
			router.push({
				name: 'Events',
			})
		})
		.catch((error) => {
			close()
			toast.error(
				error?.messages?.[0] ||
					__('This event could not be deleted. Nothing was changed.')
			)
		})
}

const conferencingOptions = computed(() => {
	return [
		{
			label: '',
			value: '',
		},
		{
			label: __('Zoom'),
			value: 'Zoom',
		},
		{
			label: __('Google Meet'),
			value: 'Google Meet',
		},
	]
})

const creditVerificationOptions = computed(() => {
	return [
		{ label: __('Manual (issued by admin)'), value: 'Manual' },
		{ label: __('Survey Only'), value: 'Survey Only' },
		{ label: __('Online Quiz'), value: 'Online Quiz' },
		{ label: __('In-Person Quiz'), value: 'In-Person Quiz' },
	]
})

// Survey Only mode always gates on the survey, so the switch reads as on
// there without mutating the stored flag; the admin's own choice survives a
// round-trip through Survey Only back to a quiz mode.
const requireSurveyForCredit = computed({
	get() {
		if (batchDetail.doc?.credit_verification === 'Survey Only') return true
		return Boolean(batchDetail.doc?.require_survey_for_credit)
	},
	set(value) {
		if (batchDetail.doc) batchDetail.doc.require_survey_for_credit = Boolean(value)
	},
})

const requireSurveyHelp = computed(() => {
	const mode = batchDetail.doc?.credit_verification
	if (mode === 'Survey Only') {
		return __('Always on in Survey Only mode: the survey is what issues the certificate.')
	}
	return __(
		'When on, the certificate waits until the attendee has submitted the survey as well as passed the quiz. When off, the survey is optional feedback.'
	)
})

const creditVerificationHelp = computed(() => {
	const mode = batchDetail.doc?.credit_verification
	if (mode === 'Manual') {
		return __(
			'Nothing issues automatically. After the event, select attendees on the Dashboard and click Issue certificate (e.g. once their Google Forms quiz is in).'
		)
	}
	if (mode === 'Online Quiz') {
		return __(
			'Attendees pass the linked quiz on the event page (and submit the survey when it is required below). The certificate issues automatically once everything is in.'
		)
	}
	if (mode === 'In-Person Quiz') {
		return __(
			'You record each quiz score from the Dashboard (and attendees submit the survey when it is required below). The certificate issues once everything is in.'
		)
	}
	return __(
		'The feedback survey alone issues the certificate. Pick a quiz mode to require a passing score.'
	)
})

const eventTypeOptions = computed(() => {
	return [
		{
			label: '',
			value: '',
		},
		{
			label: __('Live Webinar'),
			value: 'Live Webinar',
		},
		{
			label: __('In-Person'),
			value: 'In-Person',
		},
	]
})

const mediumOptions = computed(() => {
	return [
		{
			label: __('Online'),
			value: 'Online',
		},
		{
			label: __('Offline'),
			value: 'Offline',
		},
	]
})

defineExpose({
	submitEvent,
	deleteEvent,
	isDirty,
})
</script>
