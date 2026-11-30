#pragma once
#include <stdbool.h>
#include <stdint.h>
#include "driver/ledc.h"

typedef struct {
    int gpio;
    ledc_timer_t timer;
    ledc_channel_t channel;
    bool initialized;
} pwm_output_t;

esp_err_t pwm_output_init(pwm_output_t *output);
esp_err_t pwm_output_set(const pwm_output_t *output, uint8_t percent);
