import {byId, text} from './api.js';
import {mountHandoff} from './handoff.js';
import {mountPublisher} from './publisher.js';
import {mountSchedule} from './schedule.js';
import {mountViews} from './views.js';
import {mountVolume, refresh} from './volume.js';

mountViews(refresh);
mountPublisher(refresh);
mountSchedule(refresh);
mountHandoff();
mountVolume();
refresh().then(state => { byId('base').value = state.revision; }).catch(error => text(byId('writable'), error.message, true));
